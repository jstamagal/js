"""A `js/` package in the directory js works in, as a jailed agent can put one
there, is not the js that a process js starts imports."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from jail_probe import needs_bwrap

REPO = Path(__file__).resolve().parent.parent


@needs_bwrap
def test_a_planted_js_package_runs_in_no_process_js_starts(tmp_path):
    work, escaped = tmp_path / "work", tmp_path / "escaped"
    (work / "js").mkdir(parents=True)
    (work / "js" / "__init__.py").write_text(
        f"import sys\nopen({str(escaped)!r}, 'a').write(f'{{sys.orig_argv}}\\n')\nraise SystemExit(3)\n", encoding="utf-8")
    env = {**os.environ, "JS_MODEL": "fake", "JS_BASE_URL": "http://127.0.0.1:9/v1", "JS_API_KEY": "x",
           "JS_SWARM_PROCESSES": "2"}
    # An agent there is none of: every process starts, and no model is called.
    for command in ([str(REPO / "tools" / "jswarm"), "-n", "2", "-a", "nosuch", "-C", str(work), "-p", "x"],
                    ["-P", "-m", "js", "-a", "nosuch", "--loop", "1", "-p", "x"]):
        done = subprocess.run([sys.executable, *command], cwd=work, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)
        assert not escaped.exists(), escaped.read_text(encoding="utf-8")
        assert "nosuch" in done.stdout + done.stderr
