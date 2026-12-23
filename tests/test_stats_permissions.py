"""Stats use ordinary output creation permissions without changing process umask."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from js import atomic, stats

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = """
import os, sys
from pathlib import Path
from js import stats
path, mask, kind = Path(sys.argv[1]), int(sys.argv[2], 8), sys.argv[3]
os.umask(mask)
def forbidden(*args):
    raise AssertionError('stats writer must not touch process umask')
os.umask = forbidden
if kind == 'json':
    stats.write_json(path, {'ok': True})
else:
    stats.write_csv(path, [{'name': 'run', 'ok': True}])
"""


@pytest.mark.parametrize("kind", ["json", "csv"])
@pytest.mark.parametrize("mask, expected", [("022", 0o644), ("077", 0o600)])
@pytest.mark.parametrize("existing", [None, 0o600, 0o640])
def test_stats_output_permissions_follow_umask_or_existing_mode(tmp_path, kind, mask, expected, existing):
    path = tmp_path / f"stats.{kind}"
    if existing is not None:
        path.write_text("original")
        path.chmod(existing)
    process = subprocess.run([sys.executable, "-c", SCRIPT, str(path), mask, kind], capture_output=True,
                             env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert process.returncode == 0, process.stderr.decode()
    assert stat.S_IMODE(path.stat().st_mode) == (expected if existing is None else existing)
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize("kind", ["json", "csv"])
def test_stats_publication_failure_keeps_existing_bytes_mode_and_cleans_partial(tmp_path, monkeypatch, kind):
    path = tmp_path / f"stats.{kind}"
    path.write_text("original")
    path.chmod(0o640)

    def fail(*args):
        raise PermissionError("publication failed")

    monkeypatch.setattr(atomic.os, "replace", fail)
    with pytest.raises(PermissionError, match="publication failed"):
        if kind == "json":
            stats.write_json(path, {"ok": True})
        else:
            stats.write_csv(path, [{"name": "run"}])
    assert path.read_text() == "original"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert not list(tmp_path.glob(".*.tmp"))


def test_staging_name_collision_never_clobbers_unrelated_file(tmp_path, monkeypatch):
    partial = tmp_path / ".stats.json.fixed.tmp"
    partial.write_text("unrelated")
    monkeypatch.setattr(atomic.secrets, "token_hex", lambda count: "fixed")
    target = tmp_path / "stats.json"
    with pytest.raises(FileExistsError):
        stats.write_json(target, {"ok": True})
    assert partial.read_text() == "unrelated"
    assert not target.exists()
