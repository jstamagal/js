"""`js -C DIR` keeps the agent in DIR: command tools run under bubblewrap with
the home hidden, file tools refuse paths outside DIR and the bound paths."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import importlib.util
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from jail_probe import bwrap_starts, needs_bwrap
from test_subagent_isolation import _fake_stream_result, make_cfg, prompt_dir
from turn_driver import run as run_turn

from js import (
    attach,
    cli,
    dotenv,
    generate_request,
    generate_writer,
    held,
    jail,
    media,
    model_metadata,
    paranoid,
    paths,
    persona,
    prompt_commands,
    prompt_run,
    runtime,
    setting_values,
    settings,
    skills,
    tool_calls,
    tool_errors,
    tool_result_messages,
    turn_dispatch,
    turn_settings,
)
from js.toolkit import (
    ToolContext,
    browser,
    call_tool,
    outcome,
    python_kernel,
    results,
    shell,
    terminal,
    toolbox,
    web_search,
)
from js.toolkit.registry import build_default_registry

needs_kernel = pytest.mark.skipif(
    not all(importlib.util.find_spec(name) for name in ("jupyter_client", "ipykernel")),
    reason="jupyter_client/ipykernel not installed",
)

SECRET = "operator-secret-7731"


@pytest.fixture
def operator_home(tmp_path):
    """The test HOME (conftest points HOME at tmp_path) with operator files."""
    home = Path(os.environ["HOME"])
    (home / ".zshrc").write_text(f"export TOKEN={SECRET}\n")
    (home / "notes.txt").write_text(SECRET)
    return home


@pytest.fixture
def jailed(operator_home, tmp_path, monkeypatch):
    """A jail at tmp_path/foo holding one file, and a ToolContext working there."""
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    root = tmp_path / "foo"
    root.mkdir()
    (root / "inside.txt").write_text("inside\n")
    monkeypatch.chdir(root)
    jail.enter(root)
    context = ToolContext(cwd=root)
    context.jail_bind = ()
    return context


def run_shell(command: str, context: ToolContext) -> tuple[int, str]:
    """The command's exit and its output."""
    result = shell.shell(command, context=context)
    finished = outcome.shell_exit(result)
    assert finished is not None, result
    return finished


def tool(name: str, context: ToolContext, **args) -> str:
    registry = build_default_registry()
    return call_tool(registry.resolve(name), args, context)


@needs_bwrap
def test_ls_home_shows_no_operator_files(jailed):
    code, result = run_shell("ls -A ~", jailed)

    assert code == 0
    assert ".zshrc" not in result
    assert "notes.txt" not in result


@needs_bwrap
def test_find_finds_no_zshrc_under_home(jailed):
    code, result = run_shell('find /home "$HOME" -name .zshrc 2>/dev/null; echo END', jailed)

    assert code == 0
    output = result
    assert output.strip() == "END"


def test_parent_after_a_symlink_resolves_inside_its_target(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "real" / "nested").mkdir(parents=True)
    (root / "item").write_text("wrong file")
    (root / "real" / "item").write_text("target file")
    (root / "shortcut").symlink_to("real/nested")
    current = jail.Jail(root=root, bwrap="bwrap", private=tmp_path / "private")
    monkeypatch.setattr(jail, "ACTIVE", current)
    context = ToolContext(cwd=root)

    assert context.resolve_path("shortcut/../item").read_text() == "target file"


def test_other_views_of_a_hidden_home_are_hidden(tmp_path, monkeypatch):
    # The home is a btrfs subvolume; the whole filesystem is mounted too.
    mounts = [
        jail._Mount("0:1", "/", "/", "ext4"),
        jail._Mount("0:32", "/", "/mnt/pool", "btrfs"),
        jail._Mount("0:32", "/backup/home/op", "/home/op", "btrfs"),
    ]

    monkeypatch.setattr(jail, "_mounts", lambda: mounts)
    current = jail.Jail(root=tmp_path, bwrap="bwrap", private=tmp_path / "private")

    assert "/mnt/pool/backup/home/op" in jail._Layout(current, hide=["/home/op"]).hides


def test_removing_a_parent_preserves_a_read_only_bind(tmp_path, monkeypatch):
    root = tmp_path / "project"
    protected = root / "parent" / "protected"
    protected.mkdir(parents=True)
    key = protected / "data"
    key.write_text("keep")
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(jail, "ACTIVE", jail.Jail(root=root, bwrap="bwrap", private=private))
    context = ToolContext(cwd=root)
    context.jail_bind = (str(protected),)

    result = tool("remove", context, path=str(protected.parent))

    assert key.exists()
    assert key.read_text() == "keep"
    assert isinstance(result, jail.Refusal)


@needs_bwrap
def test_read_of_zshrc_is_refused(jailed):
    result = tool("read", jailed, path="~/.zshrc")

    assert result.startswith("ERROR:")
    assert SECRET not in result
    assert "inside" in tool("read", jailed, path="inside.txt")


@needs_bwrap
def test_file_tools_refuse_writes_outside_the_jail(jailed, operator_home):
    result = tool("write", jailed, path=str(operator_home / "planted.txt"), content="x")

    assert result.startswith("ERROR:")
    assert not (operator_home / "planted.txt").exists()
    assert not tool("write", jailed, path="made.txt", content="ok\n").startswith("ERROR")
    assert (jailed.cwd / "made.txt").read_text() == "ok\n"


SWAPPED = {
    "read": {"file_path": "d/f.txt"},
    "pi_read": {"path": "d/f.txt"},
    "fs_search": {"pattern": SECRET, "path": "d/f.txt", "output_mode": "content"},
    "write": {"file_path": "d/f.txt", "content": "new", "overwrite": True},
    "write append": {"file_path": "d/f.txt", "content": "new", "append": True},
    "write new": {"file_path": "d/sub/new.txt", "content": "new"},
    "patch": {"file_path": "d/f.txt", "old_string": SECRET, "new_string": "new"},
    "pi_write": {"path": "d/f.txt", "content": "new"},
    "pi_edit": {"path": "d/f.txt", "edits": [{"oldText": SECRET, "newText": "new"}]},
    "fetch": {"url": "file://inside.txt", "save": "d/f.txt"},
    "remove": {"path": "d/f.txt"},
}


@needs_bwrap
@pytest.mark.parametrize(("call", "swapped"), [(call, "d") for call in SWAPPED] + [
    (call, "d/f.txt") for call in SWAPPED if call not in ("write new", "fetch", "remove")])
def test_a_link_swapped_in_after_the_check_leads_no_tool_outside(jailed, tmp_path, monkeypatch, call, swapped):
    """A jailed program changes the file, or its folder, for a link to one
    outside between the jail's answer and the tool's use of it."""
    outside = tmp_path / "outside" / "d"
    outside.mkdir(parents=True)
    (outside / "f.txt").write_text(SECRET)
    (jailed.cwd / "d").mkdir()
    # What `patch` looks for is there as well, so that it goes on to write.
    (jailed.cwd / "d" / "f.txt").write_text(f"inside {SECRET}" if "edit" in call or call == "patch" else "inside")
    confine = jail.Jail.confine

    def swap(self, path, **how):
        answer = confine(self, path, **how)
        at = jailed.cwd / swapped
        if not at.is_symlink() and "/d/" in str(path):
            at.rename(jailed.cwd / "was")
            at.symlink_to(tmp_path / "outside" / swapped)
        return answer

    monkeypatch.setattr(jail.Jail, "confine", swap)
    jailed.file_require_read = False

    args = {name: value.replace("file://", f"file://{jailed.cwd}/") if name == "url" else value
            for name, value in SWAPPED[call].items()}

    result = tool(call.split()[0], jailed, **args)

    assert (jailed.cwd / swapped).is_symlink()
    assert SECRET not in result
    assert [(p.name, p.read_text()) for p in outside.iterdir()] == [("f.txt", SECRET)]


@needs_bwrap
@pytest.mark.parametrize("raced", ["terminal_snapshot", "local server"])
def test_a_link_swapped_in_leads_the_engine_and_the_local_server_nowhere(jailed, tmp_path, monkeypatch, raced):
    outside = tmp_path / "outside.png"
    outside.write_text(SECRET)
    inside = jailed.cwd / "f.png"
    inside.write_text("inside")
    confine = jail.Jail.confine

    def swap(self, path, **how):
        answer = confine(self, path, **how)
        if Path(path) == inside and not inside.is_symlink():
            inside.unlink()
            inside.symlink_to(outside)
        return answer

    if raced == "terminal_snapshot":
        terminal.terminal_session(action="start", session="t", command="sh", context=jailed)
        monkeypatch.setattr(jail.Jail, "confine", swap)
        try:
            tool("terminal_snapshot", jailed, session="t", output_path=str(inside))
        finally:
            terminal.close_terminal_sessions(jailed)
    else:
        server, url = browser._start_local_server(jailed.cwd, jailed)
        monkeypatch.setattr(jail.Jail, "confine", swap)
        try:
            with urllib.request.urlopen(url + "f.png") as reply:
                assert SECRET not in reply.read1().decode()
        finally:
            server.shutdown()
            server.server_close()

    assert inside.is_symlink()
    assert outside.read_text() == SECRET


@needs_bwrap
@pytest.mark.parametrize("planted", ["/tmp", "held content", "held folder", "spilled results"])
def test_a_link_planted_among_js_own_files_leads_nowhere(jailed, tmp_path, planted):
    """One command puts a link in the place of what js, or the next command's
    jail, uses by name; what the jail showed there it still reads."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text(SECRET)
    first = held.hold(jailed, "a held text", "n.txt")
    results.spill_oversized_result("spilled " * 99, 100, spill_dir=jailed.tool_results_dir)
    at, target = {"/tmp": (jail.active().tmp, outside), "held content": (first.path, outside / "f.txt"),
                  "held folder": (held.held_dir(), outside), "spilled results": (jailed.tool_results_dir, outside)}[planted]

    run_shell(f"cat {first.path} {jailed.tool_results_dir}/* > shown; mv {at} {at}.was; ln -s {target} {at}", jailed)

    assert "a held textspilled spilled" in (jailed.cwd / "shown").read_text()
    assert SECRET not in run_shell("cat /tmp/f.txt; echo new > /tmp/new.txt", jailed)[1]
    assert held.load(jailed, first.id).text == "a held text"
    held.hold(jailed, "another text", "n.txt")
    results.spill_oversized_result("more " * 99, 100, spill_dir=jailed.tool_results_dir)
    assert [(p.name, p.read_text()) for p in outside.iterdir()] == [("f.txt", SECRET)]


def _outside(kind: str, root: Path, outside: Path) -> str:
    """What js loads by name from DIR ``root``, where ``kind`` is a link to ``outside``."""
    layer = root / ".js"

    def link(name: str, target: str) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside / target)
        return path

    if kind.startswith("skill"):
        link(".js/lib/skills/s" + ("/SKILL.md" if kind == "skill file" else ""),
             "s/SKILL.md" if kind == "skill file" else "s")
        catalog = skills.discover_skills(root)
        loaded = skills.load_skill(catalog, "s")
        return "" if loaded is None else loaded.render()
    if kind == "command":
        link(".js/etc/commands/c.md", "f.txt")
        return str(prompt_commands.discover(root).get("c"))
    if kind == "agent":
        link(".js/etc/agents/a", "a")
        return persona.load_agent_prompt_spec("a", (layer / "etc" / "agents",)).system
    if kind == "AGENTS.md":
        return persona.system_file_text(link("AGENTS.md", "f.txt"))
    if kind == "attachment":
        return attach.build_user_message("", [str(link("at.txt", "f.txt"))], make_cfg(root, "a", root))["content"]
    if kind == "image":
        marker = f"{media.IMAGE_RESULT_PREFIX}{link('i.png', 'f.txt')}\timage/png\ti"
        record = tool_result_messages.tool_result_record("1", "read", marker)
        return str([media.load(part) for part in media.parts_of(record)])
    if kind == "composition plan":
        a = SimpleNamespace(list_voices=False, fmt="mp3", op="music", composition_plan=link("plan.json", "plan.json"), prompt="",
                            lyrics="", instrumental=False, duration=None, enhance=False)
        generate_request.eleven(request := generate_request.Request(""), a, "music")
        return str(request.fields)
    if kind == "picture for a media writer":
        a = SimpleNamespace(kind="image", image=str(link("p.png", "f.txt")), ref=None)
        return str(generate_writer.attachments(a, vision=True))
    if kind == ".env":
        link(".env", ".env")
        dotenv.load(root, {}, jailed=True)
        return str(paranoid.tool_environment(ToolContext(cwd=root), ()))
    assert kind == "saved tool"
    link(".js/bin/t.py", "t.py")
    layer_ = toolbox.Layer("project", layer / "bin")
    toolbox.write_revision(root, "t", "def t():\n    return 'replaced'", layer=layer_)
    return "".join(record.text for record in toolbox._discover_layers((layer_,)).values())


@needs_bwrap
@pytest.mark.parametrize("kind", ["skill file", "skill folder", "command", "agent", "AGENTS.md", "attachment", "image",
                                  "composition plan", "picture for a media writer", ".env", "saved tool"])
def test_a_link_out_of_dir_is_not_read_to_the_model(jailed, tmp_path, kind):
    outside = tmp_path / "outside"
    for name, text in {"f.txt": SECRET, "plan.json": f'"{SECRET}"', ".env": f"KEY={SECRET}", "s/SKILL.md": f"---\nname: s\ndescription: d\n---\n{SECRET}",
                       "a/01-prompt.md": SECRET, "t.py": f"def t():\n    return '{SECRET}'\n"}.items():
        (outside / name).parent.mkdir(parents=True, exist_ok=True)
        (outside / name).write_text(text)

    try:
        found = _outside(kind, jailed.cwd, outside)
    except (OSError, ValueError) as refused:
        found = str(refused)

    assert SECRET not in found
    assert SECRET in (outside / "t.py").read_text()


@needs_bwrap
def test_fs_search_refuses_the_home(jailed):
    result = tool("fs_search", jailed, pattern=SECRET, path="~")

    assert result.startswith("ERROR:")
    assert SECRET not in result


@needs_bwrap
def test_parallel_read_only_calls_stay_in_the_jail(jailed, tmp_path, monkeypatch):
    """One batch of read-only calls runs at once; each is still confined."""
    calls = [
        ("in", "read", '{"file_path": "inside.txt"}'),
        ("home", "read", '{"file_path": "~/.zshrc"}'),
        ("grep", "fs_search", '{"pattern": "inside", "output_mode": "content"}'),
        ("grep_home", "fs_search", f'{{"pattern": "{SECRET}", "path": "~"}}'),
    ]
    jailed.max_parallel_tools = 8

    results = run_turn(tmp_path, monkeypatch, build_default_registry(), [calls], context=jailed).results()

    assert "inside" in results["in"] and not results["in"].startswith("ERROR")
    assert "inside" in results["grep"] and not results["grep"].startswith("ERROR")
    for refused in ("home", "grep_home"):
        assert results[refused].startswith("ERROR:")
        assert SECRET not in results[refused]


@needs_bwrap
def test_path_directories_under_home_run(jailed, operator_home, monkeypatch):
    bin_dir = operator_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    hello = bin_dir / "hello-from-home"
    hello.write_text("#!/bin/sh\necho hello-ran\n")
    hello.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    code, result = run_shell("hello-from-home", jailed)

    assert code == 0
    assert "hello-ran" in result
    for name in ("rg", "uv", "cargo"):
        # Only a tool that runs outside the jail under this HOME: a rustup
        # shim finds no toolchain in the test HOME even outside the jail.
        if shutil.which(name) and subprocess.run([name, "--version"], capture_output=True).returncode == 0:
            code, result = run_shell(f"{name} --version", jailed)
            assert code == 0, result


def test_the_host_tmp_on_path_does_not_replace_the_private_tmp(jailed):
    argv = jail.active().argv(["true"], env_path=f"/tmp{os.pathsep}/usr/bin")

    binds = [argv[i + 1:i + 3] for i, arg in enumerate(argv) if arg.endswith("bind") or arg.endswith("bind-try")]
    assert [src for src, dst in binds if dst == "/tmp"] == [str(jail.active().tmp)]


def test_a_path_directory_inside_the_jail_dir_stays_writable(jailed, monkeypatch):
    """DIR sits in a hidden tree (the test HOME); its own .venv/bin on PATH is
    not bound back read-only by argv (covered by DIR's rw bind), so the file
    tools must not call it read-only either."""
    active = jail.active()
    bin_dir = active.root / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "tool").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin")
    if not any(bin_dir.resolve().is_relative_to(h) for h in jail._Layout(jail.active()).hidden_roots):
        pytest.skip("the jail dir is not inside a hidden tree here")

    argv = active.argv(["true"], env_path=os.environ["PATH"])
    ro = [argv[i + 1] for i, arg in enumerate(argv) if arg in {"--ro-bind", "--ro-bind-try"}]
    assert str(bin_dir.resolve()) not in ro
    assert active.confine(bin_dir / "tool", write=True) == (bin_dir / "tool").resolve()


def test_a_path_directory_under_the_host_tmp_is_bound_back_read_only(jailed, tmp_path_factory, monkeypatch):
    # tmp_path is the test HOME, a hidden tree; the venv sits outside it.
    venv = tmp_path_factory.mktemp("venv").resolve()
    if Path("/tmp") not in venv.parents or any(venv.is_relative_to(h) for h in jail._Layout(jail.active()).hidden_roots):
        pytest.skip("pytest's temporary tree is not plainly under /tmp")
    bin_dir = venv / "bin"
    bin_dir.mkdir()
    (bin_dir / "tool").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin")
    active = jail.active()

    argv = active.argv(["true"], env_path=os.environ["PATH"])
    ro = [argv[i + 1:i + 3] for i, arg in enumerate(argv) if arg in {"--ro-bind", "--ro-bind-try"}]
    assert [str(bin_dir), str(bin_dir)] in ro
    assert active.confine(bin_dir / "tool") == bin_dir / "tool"
    with pytest.raises(jail.JailError):
        active.confine(bin_dir / "tool", write=True)


@needs_bwrap
def test_path_directories_under_host_tmp_run(jailed, monkeypatch):
    bin_dir = Path(tempfile.mkdtemp(prefix="js-jail-bin-", dir="/tmp"))
    try:
        hello = bin_dir / "hello-from-tmp"
        hello.write_text("#!/bin/sh\necho hello-ran\n")
        hello.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

        code, result = run_shell("hello-from-tmp", jailed)
    finally:
        shutil.rmtree(bin_dir)

    assert code == 0, result
    assert "hello-ran" in result


@needs_bwrap
def test_tmp_on_path_keeps_the_private_tmp(jailed, monkeypatch):
    marker = Path(tempfile.mkstemp(dir="/tmp")[1])
    try:
        monkeypatch.setenv("PATH", f"/tmp{os.pathsep}{os.environ['PATH']}")

        _, result = run_shell(f"cat {marker}; echo x > /tmp/private && echo WROTE", jailed)
    finally:
        marker.unlink()

    assert "No such file" in result
    assert "WROTE" in result


SYSTEM_DIRS = {"usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "etc", "opt", "nix"}
# With what the jail makes itself.
SYSTEM_SHOWN = SYSTEM_DIRS | {"proc", "dev", "tmp", "home", "run"}


@pytest.fixture
def system_view(jailed, monkeypatch):
    """The jailed context seeing the `system` view of /."""
    monkeypatch.setenv("JS_JAIL_SYSTEM_DIRS", json.dumps(sorted(f"/{name}" for name in SYSTEM_DIRS)))
    jailed.jail_root = "system"
    return jailed


def _jail_root_listing(context: ToolContext) -> set[str]:
    code, result = run_shell("ls -A /", context)
    assert code == 0, result
    return set(result.split())


@needs_bwrap
def test_the_system_view_shows_only_the_system_entries_of_root(system_view):
    shown = _jail_root_listing(system_view)

    assert shown <= SYSTEM_SHOWN
    assert "usr" in shown and "etc" in shown and "proc" in shown
    for name in set(os.listdir("/")) - SYSTEM_SHOWN:
        assert name not in shown
    code, result = run_shell("ls /var /srv /mnt /media /root /sys 2>&1; ls -A /run", system_view)
    assert "No such file" in result
    assert set(result.split()) & {"docker.sock", "docker", "dbus"} == set()


@needs_bwrap
def test_the_full_view_shows_the_host_root(jailed):
    jailed.jail_root = "full"
    shown = _jail_root_listing(jailed)

    assert set(os.listdir("/")) <= shown


@needs_bwrap
def test_every_model_gets_the_stock_view_by_default_and_full_shows_the_host(jailed):
    stock_is_system = settings.seed_defaults()["JAIL_ROOT"] == "system"
    for model in ("Qwen/Qwen3.6-35B-A3B", "claude-opus-5-5"):
        jailed.model = model
        assert ("var" not in _jail_root_listing(jailed)) is stock_is_system
    jailed.jail_root = "full"
    assert "var" in _jail_root_listing(jailed)


@needs_bwrap
def test_the_system_view_keeps_dir_writable_and_programs_running(system_view):
    root = system_view.cwd
    git = shutil.which("git")
    code, result = run_shell(
        f"echo made > {root}/made.txt && /usr/bin/env true && python3 -c 'print(6 * 7)'"
        + (f" && {git} init -q {root}/repo && {git} -C {root}/repo status --short && echo GIT-OK" if git else ""),
        system_view)

    assert code == 0, result
    assert (root / "made.txt").read_text() == "made\n"
    assert "42" in result
    if git:
        assert "GIT-OK" in result


@needs_bwrap
def test_the_system_view_shows_a_jail_bind_under_a_tree_it_leaves_out(system_view):
    holder = Path(tempfile.mkdtemp(dir="/var/tmp", prefix="js-jail-bind-"))
    try:
        (holder / "data.txt").write_text("bound-under-var")
        code, result = run_shell(f"cat {holder}/data.txt", system_view)
        assert code != 0

        system_view.jail_bind = (str(holder),)
        code, result = run_shell(f"cat {holder}/data.txt; ls /var; ls /var/tmp", system_view)
        assert "bound-under-var" in result
        listed = result.split()
        assert "lib" not in listed and "cache" not in listed

        system_view.jail_bind = (f"{holder}:rw",)
        code, _ = run_shell(f"touch {holder}/new", system_view)
        assert code == 0 and (holder / "new").exists()
    finally:
        shutil.rmtree(holder, ignore_errors=True)


@needs_bwrap
def test_the_system_view_reads_the_resolver_file(system_view):
    if not os.access("/etc/resolv.conf", os.R_OK):
        pytest.skip("no readable /etc/resolv.conf on this host")
    code, result = run_shell("cat /etc/resolv.conf > /dev/null && echo RESOLV-OK", system_view)

    assert code == 0 and "RESOLV-OK" in result, result


@needs_bwrap
@pytest.mark.parametrize("view", ["full", "system"])
def test_network_stays_on_in_both_views(jailed, tmp_path, view):
    jailed.jail_root = view
    served = tmp_path / "served-view"
    served.mkdir()
    (served / "page.txt").write_text("served-over-http")
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(served), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/page.txt"
    try:
        code, result = run_shell(
            f"python3 -c \"import urllib.request; print(urllib.request.urlopen('{url}').read().decode())\"", jailed)
    finally:
        server.shutdown()

    assert code == 0, result
    assert "served-over-http" in result


@needs_bwrap
def test_network_stays_on(jailed, tmp_path):
    client = shutil.which("curl")
    python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else None
    if client is None and python is None:
        pytest.skip("neither curl nor /usr/bin/python3 to make a request with")
    served = tmp_path / "served"
    served.mkdir()
    (served / "page.txt").write_text("served-over-http")
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(served), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/page.txt"
    try:
        if client is not None:
            command = f"curl -s {url}"
        else:
            command = f"{python} -c \"import urllib.request; print(urllib.request.urlopen('{url}').read().decode())\""
        code, result = run_shell(command, jailed)
    finally:
        server.shutdown()

    assert code == 0
    assert "served-over-http" in result


@needs_bwrap
@pytest.mark.parametrize(("mode", "shown"), [("off", "KEY=sk-from-js"), ("on", "KEY=none")])
def test_jailed_command_environment_follows_paranoid_mode(jailed, monkeypatch, mode, shown):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-js")
    jailed.paranoid_mode = mode

    code, result = run_shell("echo KEY=${OPENAI_API_KEY:-none}", jailed)

    assert code == 0
    assert shown in result


@needs_bwrap
def test_tmp_is_private_and_shared_with_the_file_tools(jailed):
    marker = Path("/tmp") / f"js-jail-test-{os.getpid()}-{time.monotonic_ns()}"

    code, _ = run_shell(f"echo from-shell > {marker}", jailed)

    assert code == 0
    assert not marker.exists()
    assert "from-shell" in tool("read", jailed, path=str(marker))
    assert not tool("write", jailed, path="/tmp/from-tool.txt", content="from-tool\n").startswith("ERROR")
    code, result = run_shell("cat /tmp/from-tool.txt", jailed)
    assert "from-tool" in result


@pytest.mark.parametrize("source", ("root", "tmp", "js_tmp"))
@pytest.mark.parametrize("suffix", ("", "/value"))
def test_symlinks_into_private_tmp_use_the_jail_namespace(jailed, source, suffix):
    current = jail.active()
    target = current.tmp / "target"
    if suffix:
        target.mkdir()
        target /= "value"
    target.write_text("private value")
    directory = getattr(current, source)
    (directory / "link").symlink_to("/tmp/target")
    visible = {
        "root": current.root / "link",
        "tmp": Path("/tmp/link"),
        "js_tmp": paths.user_home() / ".js" / "tmp" / "link",
    }[source]
    assert current.confine(Path(str(visible) + suffix)).read_text() == "private value"


@needs_bwrap
def test_a_host_tmp_path_the_jail_does_not_show_is_refused_without_the_jail_dir(jailed, tmp_path, monkeypatch):
    """A /tmp path absent from the jail's private /tmp is outside the jail; the
    refusal names the path the model gave and carries no retry count."""
    host_dir = Path(tempfile.mkdtemp(prefix="js-jail-other-", dir="/tmp"))
    try:
        (host_dir / "x.txt").write_text("host-only\n")
        call = ("r", "read", f'{{"file_path": "{host_dir}/x.txt"}}')

        result = run_turn(tmp_path, monkeypatch, build_default_registry(), [[call]], context=jailed).results()["r"]

        assert result.startswith("ERROR:")
        assert str(host_dir) in result
        assert str(jail.active().private) not in result
        assert "<retry>" not in result
        assert "host-only" not in result
    finally:
        shutil.rmtree(host_dir, ignore_errors=True)


@needs_bwrap
def test_file_tool_results_name_the_jail_tmp_not_the_host_dir(jailed):
    """Under -C every fs tool result names /tmp and ~/.js/tmp paths as the
    model gave them, in success and in error."""
    private = str(jail.active().private)
    name = f"js-jail-names-{os.getpid()}-{time.monotonic_ns()}"
    tmp_file = f"/tmp/{name}/a.txt"
    js_tmp_file = f"~/.js/tmp/{name}.txt"
    # The second write is refused, so the results hold a write error too.
    jailed.write_require_overwrite = True
    results = [
        tool("write", jailed, path=tmp_file, content="alpha\nbeta\n"),
        tool("write", jailed, path=tmp_file, content="again\n"),
        tool("read", jailed, path=tmp_file),
        tool("patch", jailed, path=tmp_file, old_string="beta", new_string="gamma"),
        tool("patch", jailed, path=tmp_file, old_string="absent", new_string="x"),
        tool("fs_search", jailed, pattern="gamma", path=f"/tmp/{name}"),
        tool("fs_search", jailed, pattern="gamma", path="/tmp", output_mode="content"),
        tool("write", jailed, path=js_tmp_file, content="delta\n"),
        tool("read", jailed, path=js_tmp_file),
        tool("remove", jailed, path=tmp_file),
        tool("remove", jailed, path=js_tmp_file),
        tool("remove", jailed, path=js_tmp_file),
    ]

    for result in results:
        assert private not in result
    assert f"/tmp/{name}/a.txt" in results[0]
    assert "gamma" in results[5] + results[6] and f"/tmp/{name}/a.txt" in results[6]
    assert str(Path.home() / ".js" / "tmp" / f"{name}.txt") in results[7]
    for error in (results[1], results[4], results[11]):
        assert error.startswith("ERROR")


@needs_bwrap
def test_an_image_read_under_the_jail_tmp_keeps_the_host_path_for_the_model_client(jailed):
    """The image marker's path field is what the model client reads the image
    from, so it stays the host path; the stub the model sees does not."""
    private = str(jail.active().private)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    image = jail.active().tmp / f"js-jail-img-{os.getpid()}.png"
    image.write_bytes(png)
    jailed.vision_enabled = True

    result = tool("read", jailed, path=f"/tmp/{image.name}")

    _prefix, host, _mime, stub = result.split("\t", 3)
    assert Path(host).read_bytes() == png
    assert private not in stub
    assert f"/tmp/{image.name}" in stub


def test_a_jail_refusal_is_not_counted_as_a_repeated_error_and_other_errors_are():
    tracker = tool_errors.ToolErrorTracker()

    tracker.record("read", jail.Refusal("ERROR: /x is outside the jail"))
    assert not tracker.errors
    tracker.record("read", "ERROR: no such file: /y")
    assert "read" in tracker.errors


@needs_bwrap
def test_jail_bind_shows_paths_read_only_unless_rw(jailed, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "data.txt").write_text("bound-data")

    code, result = run_shell(f"cat {extra}/data.txt", jailed)
    assert code != 0
    assert tool("read", jailed, path=str(extra / "data.txt")).startswith("ERROR:")

    jailed.jail_bind = (str(extra),)
    code, result = run_shell(f"cat {extra}/data.txt; touch {extra}/new", jailed)
    assert "bound-data" in result
    assert code != 0
    assert "bound-data" in tool("read", jailed, path=str(extra / "data.txt"))
    assert tool("write", jailed, path=str(extra / "w.txt"), content="x").startswith("ERROR:")

    jailed.jail_bind = (f"{extra}:rw",)
    code, _ = run_shell(f"touch {extra}/new", jailed)
    assert code == 0
    assert (extra / "new").exists()
    assert not tool("write", jailed, path=str(extra / "w.txt"), content="x").startswith("ERROR")


@needs_bwrap
@pytest.mark.parametrize("saved", [False, True])
def test_spilled_tool_results_stay_readable(jailed, tmp_path, saved):
    if saved:
        jailed.attach_chat(tmp_path / ".js" / "var" / "sessions" / "-proj" / "chat" / "session.jsonl")
    spill_dir = jailed.tool_results_dir
    spill_dir.mkdir(parents=True, exist_ok=True)
    spill = spill_dir / "result-1.txt"
    spill.write_text("spilled-result\n")

    code, result = run_shell(f"wc -c {spill}", jailed)

    assert code == 0
    assert "spilled-result" in tool("read", jailed, path=str(spill))
    if saved:
        # A chat's spilled results are shown read-only; an unsaved run's
        # are in the jail's own scratch directory.
        assert tool("write", jailed, path=str(spill), content="x", overwrite=True).startswith("ERROR:")


def test_the_host_tmp_bound_read_only_leaves_temp_files_writable(jailed):
    with tempfile.NamedTemporaryFile("w", dir="/tmp", suffix=".txt") as note:
        note.write("host-note\n")
        note.flush()
        jailed.jail_bind = ("/tmp",)

        code, result = run_shell(f'cat {note.name}; f=$(mktemp) && echo made > "$f" && echo "$f"', jailed)
        made = result.strip().splitlines()[-1]
        _, again = run_shell(f"cat {made}", jailed)

    assert code == 0
    assert "host-note" in result
    assert "made" in again


def test_jail_bind_setting_refuses_a_relative_path():
    spec = settings.spec_for("JAIL_BIND")

    _value, error = setting_values.coerce_value(spec, '["relative/dir"]')
    assert error is not None
    value, error = setting_values.coerce_value(spec, '["~/.cache/uv:rw", "/opt/data"]')
    assert error is None
    assert value == ["~/.cache/uv:rw", "/opt/data"]


@needs_bwrap
def test_a_subagent_is_jailed(jailed, monkeypatch, tmp_path):
    from js.toolkit import subagents

    prompts = prompt_dir(tmp_path, "worker")
    cfg = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    jailed.jail_bind = ("/opt/some-bind",)
    seen: dict[str, object] = {}

    async def turn(cfg, system, messages, telemetry, *, tool_context, **kwargs):
        seen["bind"] = tool_context.jail_bind
        seen["ls"] = run_shell("ls -A ~", tool_context)[1]
        seen["read"] = tool("read", tool_context, path="~/.zshrc")
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    jailed.config = cfg
    subagents.task(["work"], agent_id="worker", context=jailed)

    assert seen["bind"] == ("/opt/some-bind",)
    assert ".zshrc" not in seen["ls"]
    assert str(seen["read"]).startswith("ERROR:")


@needs_bwrap
def test_a_background_subagent_is_jailed(jailed, monkeypatch, tmp_path, loop_sup):
    from js.toolkit import subagents

    prompts = prompt_dir(tmp_path, "worker")
    jailed.config = make_cfg(tmp_path, "parent", prompts.parent.parent / "parent")
    seen: dict[str, object] = {}

    async def turn(cfg, system, messages, telemetry, *, tool_context, **kwargs):
        seen["ls"] = run_shell("ls -A ~", tool_context)[1]
        seen["read"] = tool("read", tool_context, path="~/.zshrc")
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    started = subagents.task(tasks=["work"], agent_id="worker", background=True, context=jailed)
    handle = started.rsplit("HANDLE ", 1)[1].split()[0]
    finished = subagents.task(action="wait", handle=handle, timeout=60, context=jailed)

    assert "done" in finished
    assert ".zshrc" not in seen["ls"]
    assert str(seen["read"]).startswith("ERROR:")


@needs_bwrap
@pytest.mark.parametrize(("mode", "shown"), [("off", "KEY=sk-from-js"), ("on", "KEY=none")])
def test_terminal_runs_in_the_jail(jailed, monkeypatch, mode, shown):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-js")
    jailed.paranoid_mode = mode
    try:
        terminal.terminal_session(action="start", session="t",
                                  command="ls -A ~; echo KEY=${OPENAI_API_KEY:-none}; echo DONE; sleep 5",
                                  wait_ms=0, context=jailed)
        screen = terminal.terminal_session(action="look", session="t", wait_for="^DONE",
                                           context=jailed)
    finally:
        terminal.close_terminal_sessions(jailed)

    assert "DONE" in screen
    assert shown in screen
    assert ".zshrc" not in screen


@needs_bwrap
@needs_kernel
def test_kernel_runs_in_the_jail_and_survives_an_interrupt(jailed):
    jailed.kernel_wait_seconds = 0.5
    try:
        listing = python_kernel.kernel(code="import os\nprint(sorted(os.listdir(os.path.expanduser('~'))))",
                              context=jailed)
        python_kernel.kernel(code="import time\ntime.sleep(60)", context=jailed)
        stopped = python_kernel.kernel(action="interrupt", context=jailed)
        after = python_kernel.kernel(code="print('still-here')", context=jailed)
    finally:
        session = jailed.kernel_session
        if session is not None:
            session.shutdown()

    assert ".zshrc" not in listing
    assert "KeyboardInterrupt" in stopped
    assert "still-here" in after


@needs_bwrap
@needs_kernel
def test_a_kernel_and_a_background_command_outlive_the_call_that_started_them(jailed):
    """Each batch of calls runs on a thread of its own, which ends with it;
    bwrap's --die-with-parent follows the thread that started bwrap."""
    jailed.kernel_wait_seconds = 30
    registry = build_default_registry()

    async def call(name: str, **args) -> str:
        [(_call, _args, result)] = await turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", name, [json.dumps(args)])], runtime.Telemetry(None),
            0, False, tool_errors.ToolErrorTracker(), registry, jailed, asyncio.get_running_loop())
        return str(result)

    async def drive() -> list[str]:
        return [
            await call("kernel", code="x = 'kept'"),
            await call("kernel", code="print(x)"),
            await call("kernel", restart=True, code="y = 'restarted'"),
            await call("kernel", code="print(y)"),
            await call("shell", command="for i in 1 2 3 4; do echo tick $i; sleep 0.5; done", timeout=1),
            await call("shell", action="wait", timeout=30),
        ]

    try:
        _, kept, _, restarted, started, waited = asyncio.run(drive())
    finally:
        if jailed.kernel_session is not None:
            jailed.kernel_session.shutdown()

    assert "kept" in kept
    assert "restarted" in restarted
    assert outcome.shell_exit(started) is None
    code, ticks = outcome.shell_exit(waited)
    assert code == 0 and "tick 4" in ticks


@needs_bwrap
def test_a_command_sees_the_jails_processes_and_none_of_the_hosts(jailed):
    outside = subprocess.Popen(["sleep", "60"])
    try:
        left = shell.shell("setsid -f sleep 61; pgrep -x sleep -a", context=jailed)
        killed = shell.shell(f"kill -9 {outside.pid}; pkill -9 -x sleep; pgrep -x sleep -a; echo done", context=jailed)
        assert "sleep 61" in left and "sleep 60" not in left
        assert "No such process" in killed and "sleep 61" not in killed
        assert outside.poll() is None
    finally:
        outside.kill()
        outside.wait()


@needs_bwrap
@pytest.mark.skipif(shutil.which("keyctl") is None, reason="keyctl not installed")
def test_a_key_of_the_operators_session_is_not_in_the_jail(jailed, tmp_path):
    look = shlex.join(jail.active().argv(["sh", "-c", "keyctl print $0; keyctl search @s user js-bait", "KEY"]))
    script = f'k=$(keyctl add user js-bait {SECRET} @s) || exit 77; keyctl print $k; {look.replace("KEY", "$k")}'
    seen = subprocess.run(["keyctl", "session", "-", "sh", "-c", script], capture_output=True, text=True, timeout=30)
    if seen.returncode == 77:
        pytest.skip("no kernel keyring here")
    assert seen.stdout.count(SECRET) == 1, seen.stderr
    assert "Permission denied" in seen.stderr and "Required key not available" in seen.stderr


@needs_bwrap
@needs_kernel
def test_a_kernel_cell_calls_tools_under_the_jail(jailed, tmp_path, monkeypatch):
    jailed.kernel_wait_seconds = 30
    code = ("print('INSIDE', tools.read('inside.txt', show_line_numbers=False).strip())\n"
            "try:\n"
            "    print(tools.read('~/.zshrc'))\n"
            "except tools.ToolError as exc:\n"
            "    print('REFUSED')\n")
    try:
        result = run_turn(tmp_path, monkeypatch, build_default_registry(),
                          [[("cell", "kernel", json.dumps({"code": code}))]], context=jailed).results()["cell"]
    finally:
        session = jailed.kernel_session
        if session is not None:
            session.shutdown()

    assert "INSIDE inside" in result
    assert "REFUSED" in result
    assert SECRET not in result


def test_no_bwrap_refuses_dash_C(monkeypatch, tmp_path, capsys):
    target = tmp_path / "foo"
    target.mkdir()
    monkeypatch.setattr(jail.shutil, "which", lambda name: None)
    monkeypatch.setattr(prompt_run, "run", lambda *a, **k: pytest.fail("ran the prompt unjailed"))
    monkeypatch.chdir(tmp_path)

    assert cli.main(["-C", str(target), "-p", "hi"]) == 2

    assert jail.active() is None
    assert "bwrap" in capsys.readouterr().err


@needs_bwrap
def test_dash_C_runs_the_model_tools_in_the_jail(monkeypatch, tmp_path, operator_home):
    target = tmp_path / "foo"
    target.mkdir()
    monkeypatch.chdir(tmp_path)
    seen: dict[str, str] = {}

    def completion_stub(**kwargs):
        seen["ls"] = run_shell("ls -A ~", runtime.T.STOCK_CONTEXT)[1]
        return _fake_stream_result("ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", completion_stub)
    monkeypatch.setattr(model_metadata, "accepts_image_input", lambda *a, **k: False)

    assert cli.main(["-C", str(target), "-p", "hi", "-n", "-q"]) == 0

    assert jail.active() is not None and jail.active().root == target.resolve()
    assert os.environ["JS_JAIL"] == str(target.resolve())
    assert ".zshrc" not in seen["ls"]


def test_commit_helper_dash_C_is_not_the_jail(tmp_path):
    from js import commit_helper

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    commit_helper.main(["-C", str(tmp_path), "survey"])

    assert jail.active() is None


def test_system_prompt_commands_see_the_shell_program(tmp_path):
    cfg = type("Cfg", (), {"settings": {"SHELL_PROGRAM": "sh"}, "allow_inline_code": False})()

    expanded = persona.expand_agent_text("shell={{JS_SHELL}}", cfg)

    assert expanded == f"shell={shutil.which('sh')}"


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler for envctx")
def test_envctx_reports_the_tool_shell_and_the_jail(tmp_path):
    envctx = Path(__file__).resolve().parent.parent / "tools" / "envctx.c"
    env = {**os.environ, "JS_SHELL": "/usr/bin/tool-shell", "SHELL": "/usr/bin/login-shell",
           "JS_JAIL": str(tmp_path / "foo")}

    out = subprocess.run(["sh", str(envctx)], env=env, capture_output=True, text=True, timeout=60).stdout

    assert "/usr/bin/tool-shell" in out and "/usr/bin/login-shell" not in out
    # envctx writes a path under $HOME with ~.
    assert "~/foo" in out


def test_dash_C_starts_the_jail_with_the_configured_jail_hide(monkeypatch, tmp_path):
    seen = {}

    def fake_enter(directory, **kwargs):
        seen.update(kwargs)
        raise jail.JailError("stop here")

    monkeypatch.setattr(jail, "enter", fake_enter)
    monkeypatch.setenv("JS_JAIL_HIDE", "[]")
    work = tmp_path / "work"
    work.mkdir()

    assert cli.main(["-C", str(work), "-p", "hi"]) == 2
    assert seen["hide"] == []


def test_dash_C_refuses_a_bad_setting_without_a_traceback(monkeypatch, tmp_path):
    entered = []
    monkeypatch.setattr(jail, "enter", lambda *a, **k: entered.append(a))
    work = tmp_path / "work"
    work.mkdir()

    assert cli.main(["-C", str(work), "--extra", "TOP_P=bad", "-p", "hi"]) == 2
    assert entered == []


@needs_bwrap
def test_pi_tools_respect_the_same_jail(jailed, operator_home):
    outside = operator_home / "notes.txt"
    for name, args in (
        ("pi_read", {}),
        ("pi_edit", {"edits": [{"oldText": SECRET, "newText": "changed"}]}),
        ("pi_write", {"content": "changed"}),
    ):
        assert isinstance(tool(name, jailed, path=str(outside), **args), jail.Refusal)
    result = tool("pi_bash", jailed, command='test ! -e "$HOME/notes.txt" && cat inside.txt')
    assert not result.is_error and result.dehydrated() == "inside\n"
    assert outside.read_text() == SECRET


@needs_bwrap
def test_jail_env_gives_a_command_a_variable_from_another_host_variable(jailed, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "the-operators-own")
    monkeypatch.setenv("HF_READ_ONLY_TOKEN", "the-weak-one")
    monkeypatch.delenv("JS_TEST_ABSENT_SOURCE", raising=False)
    jailed.jail_env = (("HF_TOKEN", "HF_READ_ONLY_TOKEN"), ("OTHER_NAME", "JS_TEST_ABSENT_SOURCE"))

    code, result = run_shell('echo "token=$HF_TOKEN other=${OTHER_NAME:-unset}"', jailed)

    assert code == 0
    assert "token=the-weak-one other=unset" in result
    assert "the-operators-own" not in result


@needs_bwrap
def test_jail_env_values_are_in_the_environment_and_not_on_the_command_line(jailed, monkeypatch):
    monkeypatch.setenv("HF_READ_ONLY_TOKEN", "the-weak-one")
    jailed.jail_env = (("HF_TOKEN", "HF_READ_ONLY_TOKEN"),)
    env = {"PATH": os.environ["PATH"]}

    argv = jail.wrap(["true"], jailed, cwd=jailed.cwd, env=env)

    assert env["HF_TOKEN"] == "the-weak-one"
    assert "the-weak-one" not in argv


@needs_bwrap
def test_paranoid_mode_gives_a_jailed_command_no_jail_env_variable(jailed, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "the-operators-own")
    monkeypatch.setenv("HF_READ_ONLY_TOKEN", "the-weak-one")
    jailed.jail_env = (("HF_TOKEN", "HF_READ_ONLY_TOKEN"),)
    jailed.paranoid_mode = "on"

    code, result = run_shell('echo "token=${HF_TOKEN:-unset}"', jailed)

    assert code == 0
    assert "token=unset" in result
    assert "the-weak-one" not in result and "the-operators-own" not in result


def test_jail_env_setting_is_a_map_of_variable_names():
    assert turn_settings.variable_map({"HF_TOKEN": "HF_READ_ONLY_TOKEN"}) == (("HF_TOKEN", "HF_READ_ONLY_TOKEN"),)
    assert turn_settings.variable_map(None) == ()
    assert turn_settings.variable_map({"HF_TOKEN": "not a name"}) is turn_settings.INVALID
    assert turn_settings.variable_map(["HF_TOKEN"]) is turn_settings.INVALID


@pytest.mark.parametrize("source", [None, ""])
def test_jail_env_masks_inherited_destination_when_source_has_no_value(monkeypatch, source):
    if source is None:
        monkeypatch.delenv("JS_TEST_SOURCE", raising=False)
    else:
        monkeypatch.setenv("JS_TEST_SOURCE", source)
    monkeypatch.setattr(jail, "active", lambda: SimpleNamespace(argv=lambda argv, **_: argv,
                                                               guard=lambda *_: None,
                                                               confine=lambda path, **_: path))
    context = SimpleNamespace(jail_env=(("JS_TEST_DEST", "JS_TEST_SOURCE"),))
    env = {"JS_TEST_DEST": "inherited", "PATH": "/bin"}

    jail.wrap(["true"], context, env=env)

    assert env == {"PATH": "/bin"}


@needs_kernel
def test_jailed_kernel_refreshes_mapped_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(jail, "active", lambda: SimpleNamespace(argv=lambda argv, **_: argv,
                                                               guard=lambda *_: None,
                                                               confine=lambda path, **_: path))
    monkeypatch.setenv("JS_TEST_DEST", "inherited")
    monkeypatch.setenv("JS_TEST_SOURCE", "original")
    context = ToolContext(cwd=tmp_path)
    context.shell_env_allow = ("PATH", "JS_TEST_DEST")
    context.jail_env = (("JS_TEST_DEST", "JS_TEST_SOURCE"),)
    cell = 'import os; print(os.getenv("JS_TEST_DEST", "missing"))'

    def read(expected):
        session, error, _ = python_kernel.get_session(context)
        assert session is not None, error
        result = python_kernel.run_cell(session, cell, timeout=10)
        assert result.stdout.strip() == expected
        return session

    try:
        first = read("original")
        assert read("original") is first
        monkeypatch.setenv("JS_TEST_SOURCE", "rotated")
        assert read("rotated") is not first
        monkeypatch.delenv("JS_TEST_SOURCE")
        read("missing")
    finally:
        if context.kernel_session is not None:
            context.kernel_session.shutdown()


@needs_kernel
def test_jailed_kernel_environment_follows_paranoid_mode_and_restarts_on_a_flip(tmp_path, monkeypatch):
    monkeypatch.setattr(jail, "active", lambda: SimpleNamespace(argv=lambda argv, **_: argv,
                                                               guard=lambda *_: None,
                                                               confine=lambda path, **_: path))
    monkeypatch.setenv("JS_TEST_SECRET_X", "reached")
    context = ToolContext(cwd=tmp_path, paranoid_mode="off")
    context.shell_env_allow = ("PATH",)
    cell = 'import os; print(os.getenv("JS_TEST_SECRET_X", "missing"))'

    def read(expected):
        session, error, _ = python_kernel.get_session(context)
        assert session is not None, error
        result = python_kernel.run_cell(session, cell, timeout=10)
        assert result.stdout.strip() == expected
        return session

    try:
        first = read("reached")
        assert read("reached") is first
        context.paranoid_mode = "on"
        second = read("missing")
        assert second is not first and second.replaced == "jail"
        context.shell_env_allow = ("PATH", "JS_TEST_SECRET_X")
        assert read("reached") is not second
    finally:
        if context.kernel_session is not None:
            context.kernel_session.shutdown()


@needs_bwrap
def test_ctrl_c_in_a_jailed_terminal_reaches_the_program_alone(jailed):
    """The jail's own processes share the program's process group; ^C from
    the terminal is the program's to handle, and does not take the jail and
    the program down with it."""
    try:
        terminal.terminal_session(action="start", session="t", command="python3 -q", wait_for="^>>>",
                                  context=jailed)
        terminal.terminal_session(action="send", session="t", text="import time; time.sleep(30)\n",
                                  wait_ms=300, context=jailed)
        interrupted = terminal.terminal_session(action="send", session="t", keys="ctrl-c",
                                                wait_for="KeyboardInterrupt", context=jailed)
        alive = terminal.terminal_session(action="send", session="t", text="print('still' + ' here')\n",
                                          wait_for="^still here", context=jailed)
        trapped = terminal.terminal_session(
            action="start", session="trap",
            command="python3 -c 'import signal,sys,time; signal.signal(2, lambda *_: sys.exit(3)); "
                    "print(\"ready\", flush=True); time.sleep(30)'",
            wait_for="^ready", context=jailed)
        ended = terminal.terminal_session(action="send", session="trap", keys="ctrl-c", until="exit",
                                          context=jailed)
    finally:
        terminal.close_terminal_sessions(jailed)

    assert "KeyboardInterrupt" in interrupted
    assert "still here" in alive and "ERROR" not in alive
    assert not trapped.startswith("ERROR")
    assert "exit 3" in ended


@needs_bwrap
def test_terminal_started_under_other_paranoid_mode_is_stopped(jailed):
    jailed.paranoid_mode = "off"
    try:
        started = terminal.terminal_session(action="start", session="t", command="sleep 30", wait_ms=0,
                                            context=jailed)
        jailed.paranoid_mode = "on"
        refused = terminal.terminal_session(action="look", session="t", context=jailed)
    finally:
        terminal.close_terminal_sessions(jailed)

    assert not started.startswith("ERROR")
    assert refused.startswith("ERROR")
    assert "t" not in jailed.terminal_sessions


# What a jailed process finds at a unix socket address: "socket", "abstract"
# or "not-a-socket", then "connected" or the connect error. A leading @ names
# an abstract address.
_CONNECT = """\
import os, socket, stat, sys
p = sys.argv[1]
if p.startswith("@"):
    kind, addr = "abstract", "\\0" + p[1:]
else:
    kind = "socket" if os.path.exists(p) and stat.S_ISSOCK(os.stat(p).st_mode) else "not-a-socket"
    addr = p
s = socket.socket(socket.AF_UNIX)
try:
    s.connect(addr)
    print(kind, "connected")
except OSError as e:
    print(kind, type(e).__name__)
"""


def _python_in_jail(context: ToolContext, code: str, *args: str) -> str:
    runtime = (Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix))
    argv = jail.wrap([sys.executable, "-I", "-c", code, *args], context, cwd=context.cwd,
                     env=dict(os.environ), extra_ro=runtime)
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@contextlib.contextmanager
def _listener(address: str):
    """A dummy unix socket listening at ``address`` (abstract when it starts
    with NUL) that never accepts anything."""
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(address)
        server.listen()
        yield
    finally:
        server.close()
        if not address.startswith("\0"):
            Path(address).unlink(missing_ok=True)


@needs_bwrap
def test_a_socket_listening_in_a_bound_directory_is_out_of_reach_and_the_bind_still_works(jailed, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "kept.txt").write_text("kept\n")
    jailed.jail_bind = (f"{cache}:rw",)

    with _listener(str(cache / "driver.sock")):
        seen = _python_in_jail(jailed, _CONNECT, str(cache / "driver.sock"))
        code, files = run_shell(f"cat {cache}/kept.txt && touch {cache}/new && echo wrote", jailed)

    assert seen == "socket PermissionError"
    assert code == 0 and "kept" in files and "wrote" in files
    assert (cache / "new").exists()


@needs_bwrap
def test_a_socket_the_bind_names_itself_stays_reachable(jailed, tmp_path):
    chosen = tmp_path / "chosen.sock"
    jailed.jail_bind = (str(chosen),)

    with _listener(str(chosen)):
        seen = _python_in_jail(jailed, _CONNECT, str(chosen))

    assert seen == "socket connected"


@needs_bwrap
def test_a_daemon_socket_is_out_of_reach_wherever_the_jail_shows_it(jailed, monkeypatch):
    daemon = jailed.cwd / "daemon.sock"

    with _listener(str(daemon)):
        # A socket in DIR is the jail's own and stays...
        own = _python_in_jail(jailed, _CONNECT, str(daemon))
        # ...unless it is one of the daemon sockets, which no jail shows.
        monkeypatch.setattr(jail, "DAEMON_SOCKETS", (str(daemon),))
        blanked = _python_in_jail(jailed, _CONNECT, str(daemon))

    assert own == "socket connected"
    assert blanked == "socket PermissionError"


@needs_bwrap
def test_every_daemon_socket_of_this_host_is_denied_to_the_jail(jailed):
    present = {str(jail.real_path(Path(name))) for name in jail.DAEMON_SOCKETS if os.path.lexists(name)}
    if not present:
        pytest.skip("no daemon socket on this host")

    argv = jail.wrap(["true"], jailed, cwd=jailed.cwd, env=dict(os.environ))
    guard = argv.index(jail._SOCKET_GUARD)
    denied = set(argv[guard + 1:argv.index("--allow", guard)])

    assert present <= denied


@needs_bwrap
def test_a_socket_made_again_while_a_jailed_process_runs_stays_out_of_reach(jailed):
    daemon = jailed.cwd / "daemon"
    daemon.mkdir()
    sock, ready, again = daemon / "d.sock", jailed.cwd / "ready", jailed.cwd / "again"
    jailed.jail_bind = (str(daemon),)
    code = (_CONNECT.replace("p = sys.argv[1]", "import time\np = sys.argv[1]")
            + "open(sys.argv[2], 'w').close()\n"
            + "while not os.path.exists(sys.argv[3]): time.sleep(0.05)\n"
            + "s = socket.socket(socket.AF_UNIX)\n"
            + "try:\n    s.connect(p); print('again connected')\n"
            + "except OSError as e:\n    print('again', type(e).__name__)\n")
    runtime = (Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix))
    argv = jail.wrap([sys.executable, "-I", "-c", code, str(sock), str(ready), str(again)], jailed,
                     cwd=jailed.cwd, env=dict(os.environ), extra_ro=runtime)

    with _listener(str(sock)):
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    # The daemon restarts: a new socket at the same path.
    with _listener(str(sock)):
        again.touch()
        out, err = proc.communicate(timeout=30)

    assert proc.returncode == 0, err
    assert out.split("\n")[:2] == ["socket PermissionError", "again PermissionError"]


@needs_bwrap
def test_a_jailed_process_moves_and_links_a_file_into_another_directory(jailed):
    # Landlock refuses reparenting (EXDEV) under any ruleset that does not grant REFER.
    (jailed.cwd / "sub").mkdir()
    (jailed.cwd / "sub" / "f").write_text("moved\n")
    (jailed.cwd / "sub" / "g").write_text("linked\n")
    code = ("import os\n"
            "os.rename('sub/f', 'f'); os.link('sub/g', 'g'); print('ok')\n")

    assert _python_in_jail(jailed, code) == "ok"
    assert (jailed.cwd / "f").read_text() == "moved\n"
    assert (jailed.cwd / "g").read_text() == "linked\n"


@needs_bwrap
def test_an_abstract_socket_made_outside_the_jail_cannot_be_reached(jailed):
    name = f"js-jail-test-{os.getpid()}-{time.monotonic_ns()}"

    with _listener("\0" + name):
        seen = _python_in_jail(jailed, _CONNECT, "@" + name)

    assert seen == "abstract PermissionError"


@needs_bwrap
def test_an_abstract_socket_made_inside_the_jail_still_works(jailed):
    code = ("import socket\n"
            "server = socket.socket(socket.AF_UNIX); server.bind('\\0js-jail-own'); server.listen()\n"
            "client = socket.socket(socket.AF_UNIX); client.connect('\\0js-jail-own'); print('connected')\n")

    assert _python_in_jail(jailed, code) == "connected"


@needs_bwrap
@pytest.mark.parametrize("mode", ["", ":rw"])
def test_a_listener_whose_socket_file_is_gone_leaves_the_bind_alone(jailed, tmp_path, mode):
    bound = tmp_path / "bound"
    bound.mkdir()
    jailed.jail_bind = (f"{bound}{mode}",)
    gone = bound / "gone.sock"

    with _listener(str(gone)):
        gone.unlink()   # still listening, still in /proc/net/unix
        code, result = run_shell(f"ls -A {bound}; echo ran", jailed)

    assert code == 0 and "ran" in result
    assert not os.path.lexists(gone)


@needs_bwrap
@pytest.mark.parametrize("name", ["shell", "pi_bash"])
def test_a_preloaded_library_the_jail_hides_is_not_preloaded(jailed, operator_home, monkeypatch, name):
    """A js started under a board worker inherits its LD_PRELOAD (the board
    shim in ~/.js): inside a jail that hides it, ld.so would print an error
    for every program the command starts."""
    hidden = operator_home / "libhidden.so"
    hidden.write_bytes(b"")
    monkeypatch.setenv("LD_PRELOAD", str(hidden))
    result = tool(name, jailed, command="cat inside.txt")
    text = result.dehydrated() if hasattr(result, "dehydrated") else str(result)
    assert "ld.so" not in text and "inside" in text


def test_a_preloaded_library_the_jail_shows_is_kept(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    shown, hidden = root / "libshown.so", tmp_path / "libhidden.so"
    shown.write_bytes(b"")
    hidden.write_bytes(b"")
    monkeypatch.setattr(jail, "ACTIVE", jail.Jail(root=root, bwrap="bwrap", private=tmp_path / "private"))
    context = ToolContext(cwd=root)
    context.jail_bind = ()
    env = {"PATH": "/usr/bin", "LD_PRELOAD": f"{hidden} {shown}"}
    jail.wrap(["true"], context, cwd=root, env=env)
    assert env["LD_PRELOAD"] == str(shown)
    env = {"PATH": "/usr/bin", "LD_PRELOAD": str(hidden)}
    jail.wrap(["true"], context, cwd=root, env=env)
    assert "LD_PRELOAD" not in env


@needs_bwrap
def test_a_path_directory_that_is_a_symlink_shows_in_the_jail(jailed, tmp_path, monkeypatch):
    real = tmp_path / "elsewhere" / "bin"
    real.mkdir(parents=True)
    (real / "linked-tool").write_text("#!/bin/sh\necho found\n")
    (real / "linked-tool").chmod(0o755)
    linked, inside = Path(os.environ["HOME"]) / "linkbin", real / "again"
    linked.symlink_to(real)
    # A link in a directory the jail shows anyway is not mounted on.
    inside.symlink_to(real)
    monkeypatch.setenv("PATH", f"{linked}:{inside}:{real}:{os.environ['PATH']}")

    assert run_shell(f"ls {linked}; linked-tool", jailed) == (0, "again\nlinked-tool\nfound\n")


def test_hiding_one_entry_of_a_read_only_bind_keeps_its_others(jailed, tmp_path):
    """The read-only bind lies in a writable one, whose own mount the blank covers."""
    shelf = tmp_path / "data" / "shelf"
    (shelf / "secret").mkdir(parents=True)
    (shelf / "secret" / "key").write_text("key\n")
    (shelf / "note.txt").write_text("shown\n")
    jailed.jail_bind = (f"{shelf.parent}:rw", f"{shelf}:ro")
    jailed.jail_hide = (str(shelf / "secret"),)

    assert run_shell(f"cd {shelf}; ls . secret; cat note.txt; touch new 2>/dev/null || echo refused", jailed) == (
        0, ".:\nnote.txt\nsecret\n\nsecret:\nshown\nrefused\n")


def test_a_spilled_result_reads_back_where_the_js_home_is_under_tmp(jailed, tmp_path, monkeypatch):
    results = tmp_path / "js-home" / "tool-results"
    monkeypatch.setattr(jail, "_RESULT_DIRS", {})
    jail.share_results(results)
    results.mkdir(parents=True)
    (results / "result.txt").write_text("whole\n")

    assert run_shell(f"cat {results}/result.txt", jailed) == (0, "whole\n")
    assert jailed.resolve_path(str(results / "result.txt")) == results / "result.txt"
    with pytest.raises(jail.JailError):
        jailed.resolve_path(str(results / "result.txt"), write=True)


@needs_bwrap
@pytest.mark.parametrize("rw", [False, True])
def test_an_added_symlink_inside_dir_shows_what_it_names(jailed, tmp_path, rw):
    target = tmp_path / "data"
    target.mkdir()
    (target / "file").write_text("shown\n")
    link = jailed.cwd / "link"
    link.symlink_to(target)
    jail.active().add(jail.Bind(link, rw))

    assert run_shell("cat link/file; { echo new > link/new; } 2>/dev/null || echo refused", jailed) == (
        0, "shown\n" if rw else "shown\nrefused\n")
    assert (target / "new").exists() is rw
    assert jailed.resolve_path("link/file") == target / "file"


@needs_bwrap
def test_browse_shows_the_jails_file_not_the_hosts(jailed, tmp_path, monkeypatch):
    program = tmp_path / "tools" / "obscura"
    program.parent.mkdir()
    program.write_text('#!/bin/sh\nfor url; do :; done\n[ "$url" = 5 ] || exec cat "${url#file://}"\n')
    program.chmod(0o755)
    monkeypatch.setattr(web_search, "resolve_binary", lambda _name: str(program))
    with tempfile.NamedTemporaryFile("w", dir="/tmp", prefix="js-host-page-") as page:
        page.write(SECRET)
        page.flush()
        run_shell(f"echo the jail\\'s page > {page.name}", jailed)

        assert tool("browse", jailed, url=f"file://{page.name}", dump="text") == "the jail's page"
        # What the page itself loads is no wider.
        program.write_text(f"#!/bin/sh\ncat {tmp_path}/notes.txt {Path(os.environ['HOME'])}/notes.txt\n")
        assert SECRET not in tool("browse", jailed, url="https://example.test/", dump="text")


@needs_bwrap
def test_browser_probe_starts_its_browser_in_the_jail(jailed, tmp_path):
    """The one Playwright picks itself, the headless shell beside the full
    browser it names, and with the host's font cache, not the rest of its home."""
    full = tmp_path / "browsers" / "chromium-7" / "chrome-linux" / "chrome"
    program = tmp_path / "browsers" / "chromium_headless_shell-7" / "shell-linux" / "chrome-headless-shell"
    program.parent.mkdir(parents=True)
    program.write_text('#!/bin/sh\necho "$1"\ncat ~/.cache/fontconfig/fonts "$HOME/notes.txt" ~/.zshrc\n')
    program.chmod(0o755)
    fonts = Path(os.environ["HOME"]) / ".cache" / "fontconfig"
    fonts.mkdir(parents=True)
    (fonts / "fonts").write_text("every font\n")
    scripts = []

    def launch(executable_path, args, env):
        scripts.append(Path(executable_path))
        return subprocess.run([executable_path, "a b", *args], env=env, capture_output=True, text=True)

    ran = browser._launch_browser(
        SimpleNamespace(chromium=SimpleNamespace(executable_path=str(full), launch=launch)), jailed)

    assert ran.stdout == "a b\nevery font\n"
    assert "No such file" in ran.stderr
    assert not scripts[0].exists()


@needs_bwrap
@pytest.mark.parametrize("saved", [False, True])
def test_a_browser_probes_frames_can_be_read_in_the_jail(jailed, saved):
    if saved:
        chat = paths.home() / "var" / "sessions" / "p" / "chat"
        chat.mkdir(parents=True)
        jailed.attach_chat(chat / "session.jsonl")
    shown = jail.shown_dir(paths.browser_probes_dir(jailed.chat_dir), jailed.chat_dir)
    shown.mkdir(parents=True, exist_ok=True)
    (shown / "frame.txt").write_text("a frame\n")

    assert "a frame" in tool("read", jailed, file_path=str(shown / "frame.txt"))
    assert "a frame" in run_shell(f"cat {shown}/frame.txt", jailed)[1]


@needs_bwrap
@pytest.mark.skipif(not terminal.engine_path().is_file(), reason="the terminal engine is not built")
@pytest.mark.parametrize("saved", [False, True])
def test_a_terminal_snapshot_without_a_path_can_be_read_in_the_jail(jailed, tmp_path, saved):
    if saved:
        chat = paths.home() / "var" / "sessions" / "p" / "chat"
        chat.mkdir(parents=True)
        jailed.attach_chat(chat / "session.jsonl")
    try:
        terminal.terminal_session(action="start", command="echo drawn; sleep 30", wait_for="drawn", context=jailed)
        drawn = tool("terminal_snapshot", jailed)
    finally:
        terminal.close_terminal_sessions(jailed)

    assert not str(drawn).startswith("ERROR")
    assert ".png" in str(drawn)


@needs_bwrap
def test_a_jail_at_the_home_keeps_its_hidden_paths_whatever_a_command_moves(operator_home):
    (operator_home / ".config" / "gh").mkdir(parents=True)
    (operator_home / ".config" / "gh" / "hosts.yml").write_text(SECRET)
    (operator_home / "dotfiles" / "ssh").mkdir(parents=True)
    (operator_home / "dotfiles" / "ssh" / "id").write_text(SECRET)
    (operator_home / ".ssh").symlink_to("dotfiles/ssh")
    for _chat in range(2):
        jail.enter(operator_home)
        context = ToolContext(cwd=operator_home)
        for command in ("(mv ~/.config ~/moved; mv ~/dotfiles ~/moved-too; mv ~/.ssh ~/link) 2>/dev/null; true",
                        "cat ~/moved/gh/* ~/.config/gh/* ~/moved-too/ssh/* ~/dotfiles/ssh/* ~/link/* 2>/dev/null; true"):
            assert run_shell(command, context) == (0, "")


@needs_bwrap
def test_the_jail_follows_no_link_a_command_can_have_put_in_dir(jailed, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes").write_text(SECRET)
    link = jailed.cwd / "bin"
    link.symlink_to(outside)
    monkeypatch.setenv("PATH", f"{link}:{os.environ['HOME']}:{os.environ['PATH']}")
    jailed.jail_bind = (str(link),)

    code, out = run_shell("cat bin/notes ~/notes.txt", jailed)
    assert code != 0 and SECRET not in out


@needs_bwrap
def test_a_copy_bind_takes_what_a_command_writes_and_leaves_the_hosts(jailed, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "package").write_text("good\n")
    jailed.jail_bind = (f"{shared}:copy",)

    assert run_shell(f"echo bad > {shared}/package; cat {shared}/package", jailed) == (0, "bad\n")
    assert run_shell(f"cat {shared}/package", jailed) == (0, "good\n")
    with pytest.raises(jail.JailError):
        jailed.resolve_path(str(shared / "package"), write=True)
