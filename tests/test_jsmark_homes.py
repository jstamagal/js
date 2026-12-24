"""JS Mark's children see none of the operator's js setup: the run's work
tree is under the operator's home, whose `~/.js` a js run below it must not
take as a project layer (bench/jsmark/jsmark/homes.py)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bench" / "jsmark"))

from jsmark import homes, results  # noqa: E402

PROBE = "import json; from js import paths; print(json.dumps([str(p) for p in paths.layers()]))"


def test_a_bench_child_reads_no_js_setup_above_its_run(tmp_path, monkeypatch):
    operator = tmp_path / "operator"
    (operator / ".js").mkdir(parents=True)
    (operator / ".js" / "settings.json").write_text('{"mcp": {"servers": {}}}\n', encoding="utf-8")
    work = operator / ".cache" / "jsmark" / "work"
    monkeypatch.setattr(results, "WORK", work)
    run = work / "20261219-run"
    case = run / "agent" / "0"
    case.mkdir(parents=True)
    home = homes.make_home(case / "home-0")
    user = homes.user_home(case / "user-0")
    env = homes.child_env(ROOT, home, user)
    assert env["HOME"] == str(run)
    done = subprocess.run([sys.executable, "-c", PROBE], env=env, cwd=str(case), capture_output=True,
                          text=True, timeout=60, check=True)
    assert json.loads(done.stdout) == [str(ROOT / "defaults"), str(home.resolve())]
    identity = subprocess.run(["git", "config", "--show-origin", "user.name"], env=env, cwd=str(case), capture_output=True,
                              text=True, timeout=60, check=True)
    assert str(user) in identity.stdout
