import os
from pathlib import Path

import pytest

from js import jail, paths, settings


@pytest.fixture
def sleeping_mounts(tmp_path, monkeypatch):
    parent = tmp_path / "mounts"
    parent.mkdir()
    remote = parent / "remote share"
    local = parent / "local"
    live = parent / "live"
    absent = parent / "not-mounted"
    for point in (remote, local, live):
        point.mkdir()
    mounts = [
        jail._Mount("0:1", "/", str(remote), "autofs"),
        jail._Mount("0:2", "/", str(local), "autofs"),
        jail._Mount("0:3", "/", str(live), "nfs4"),
    ]
    fstab = (f"server:/share {str(remote).replace(' ', chr(92) + '040')} nfs4 "
             "rw,x-systemd.automount 0 0\n"
             f"/dev/sda {local} ext4 x-systemd.automount 0 0\n"
             f"server:/absent {absent} nfs defaults 0 0\n")
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        return fstab if path == Path("/etc/fstab") else original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(jail, "_mounts", lambda: mounts)
    monkeypatch.setattr(jail, "operator_homes", lambda: [])
    settings.bind_live_settings({
        "JAIL_BASE_HIDDEN_DIRS": [], "JAIL_HIDE_OPERATOR_HOME": False,
        "JAIL_HIDE_NETWORK_FILESYSTEMS": True,
    })
    yield parent, remote, local, live, absent
    settings.bind_live_settings(None)


def test_sleeping_network_automount_is_hidden_without_stat(sleeping_mounts, monkeypatch):
    _parent, remote, local, live, absent = sleeping_mounts

    def no_stat(path):
        raise AssertionError(f"unexpected stat: {path}")

    current = jail.Jail(root=_parent / "project", bwrap="bwrap", private=_parent / "private")
    layout = jail._Layout(current)
    monkeypatch.setattr(os.path, "isdir", no_stat)
    assert set(layout.hidden_roots) == {str(remote), str(live)}
    assert str(local) not in layout.hidden_roots
    assert str(absent) not in layout.hidden_roots
    assert layout.host_path(remote / "file") == str(remote / "file")


def test_sleeping_network_automount_in_shell_plan(sleeping_mounts, tmp_path, monkeypatch):
    parent, remote, local, live, _absent = sleeping_mounts
    seen = []
    mask = jail._mask_network_mounts
    scandir = os.scandir

    def guarded_scandir(path):
        assert Path(path) not in {remote, live}
        return scandir(path)

    def capture(network, hidden):
        seen.append(network)
        return mask(network, [])

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    monkeypatch.setattr(jail, "_mask_network_mounts", capture)
    current = jail.Jail(root=tmp_path / "project", bwrap="bwrap", private=tmp_path / "private")
    current.root.mkdir()
    current.private.mkdir()
    args = current.argv(["true"], hide=())
    assert seen == [{str(remote), str(live)}]
    assert ["--tmpfs", str(parent)] == args[args.index("--tmpfs"):args.index("--tmpfs") + 2]
    assert ["--dir", str(remote)] == args[args.index(str(remote)) - 1:args.index(str(remote)) + 1]
    assert ["--ro-bind-try", str(local), str(local)] == args[args.index(str(local)) - 1:args.index(str(local)) + 2]


def test_agent_discovery_recognizes_sleeping_network_automount(sleeping_mounts, tmp_path):
    _parent, remote, local, _live, _absent = sleeping_mounts
    remote_link = tmp_path / "remote-link"
    local_link = tmp_path / "local-link"
    remote_link.symlink_to(remote)
    local_link.symlink_to(local)
    assert paths.links_into_network_mount(remote_link)
    assert not paths.links_into_network_mount(local_link)


def test_network_hiding_setting_disables_sleeping_automount(sleeping_mounts, tmp_path, monkeypatch):
    settings.bind_live_settings({
        "JAIL_BASE_HIDDEN_DIRS": [], "JAIL_HIDE_OPERATOR_HOME": False,
        "JAIL_HIDE_NETWORK_FILESYSTEMS": False,
    })
    seen = []
    monkeypatch.setattr(jail, "_mask_network_mounts", lambda network, hidden: seen.append(network) or [])
    current = jail.Jail(root=tmp_path / "project", bwrap="bwrap", private=tmp_path / "private")
    current.root.mkdir()
    current.private.mkdir()
    _parent, remote, _local, _live, _absent = sleeping_mounts
    assert jail._Layout(current).hidden_roots == []
    assert jail._Layout(current).host_path(remote / "file") == str(current.tmp / remote.relative_to("/tmp") / "file")
    current.argv(["true"], hide=())
    assert seen == [set()]


def test_registered_jail_settings_can_remove_implicit_hidden_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(jail, "_mounts", lambda: [])
    monkeypatch.setattr(os.path, "isdir", lambda _path: True)
    monkeypatch.setattr(jail, "operator_homes", lambda: [str(tmp_path / "home")])
    settings.bind_live_settings({
        "JAIL_BASE_HIDDEN_DIRS": [], "JAIL_HIDE_OPERATOR_HOME": False,
        "JAIL_HIDE_NETWORK_FILESYSTEMS": False,
    })
    current = jail.Jail(root=tmp_path / "project", bwrap="bwrap", private=tmp_path / "private")
    assert jail._Layout(current).hidden_roots == []
