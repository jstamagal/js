import shlex
from types import SimpleNamespace

import pytest

from js import capped_process, jail, settings

_WRAPPER = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-ipc", "--unshare-uts",
            "--unshare-cgroup-try", "--ro-bind", "/", "/", "--",
            "/usr/bin/python", "-I", "-S", "GUARD", "/run/docker.sock", "--allow", "/srv", "--"]


@pytest.mark.parametrize(("args", "expected"), [
    (["git", "diff", "--", "f"], ["git", "diff", "--", "f"]),
    (["rg", "--", "pat"], ["rg", "--", "pat"]),
    (["echo", "ordinary"], ["echo", "ordinary"]),
    (_WRAPPER + ["git", "diff", "--", "a file"], ["git", "diff", "--", "a file"]),
    (["/bin/sh", "-c", "exec", "sh"] + _WRAPPER + ["rg", "--", "pat"], ["rg", "--", "pat"]),
    (["bwrap", "--allow", "value"], ["bwrap", "--allow", "value"]),
    (["echo", "bwrap", "--", "value"], ["echo", "bwrap", "--", "value"]),
    ("echo -- plain", ["echo -- plain"]),
])
def test_kill_audit_records_command_not_ordinary_separator(tmp_path, monkeypatch, args, expected):
    logfile = tmp_path / "kill.log"
    monkeypatch.setattr(settings, "live_value", lambda key: str(logfile))
    monkeypatch.setattr(jail, "active", lambda: SimpleNamespace(guard_program=("GUARD",)))
    process = SimpleNamespace(args=args, pid=123)
    capped_process._log_kill(process, [123, 124])
    # Quoted, so a wrapper left before it or words cut from it do not pass.
    assert repr(shlex.join(expected)) in logfile.read_text()
