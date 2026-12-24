"""Which machine JS Mark runs on, what it sends there, and how much of the
machine others used (bench/jsmark/jsmark/machines.py, load.py)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bench" / "jsmark"))

from jsmark import load, machines  # noqa: E402
from jsmark.machines import Machine  # noqa: E402


def machine(name: str, busy: float, running: int = 0) -> Machine:
    return Machine(name, (), busy, running, "ryzen-1", "")


def test_the_freer_machine_is_the_least_loaded_with_no_js_mark_running():
    assert machines.freer([machine("here", 0.5), machine("tower", 0.1)]).name == "tower"
    assert machines.freer([machine("here", 0.5), machine("tower", 0.1, running=2)]).name == "here"
    assert machines.freer([machine("here", 0.5, running=1), machine("tower", 0.1, running=1)]).name == "tower"


@pytest.fixture
def others(tmp_path, monkeypatch):
    """machines.toml with machines whose answer to the probe is a script's output."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(machines, "ANSWER_S", 1)

    def write(**answers: str) -> None:
        (tmp_path / "jsmark").mkdir(exist_ok=True)
        lines = []
        for name, script in answers.items():
            (tmp_path / name).write_text(script)
            lines.append(f'{name} = "sh {tmp_path / name}"\n')
        (tmp_path / "jsmark" / "machines.toml").write_text("".join(lines))
    return write


def answers(average: float, threads: int, running: int = 0) -> str:
    return (f"echo {average} 0 0 1/9 9; echo {threads}; echo {running}; echo AMD Ryzen 5 9600X 6-Core Processor\n")


def test_load_is_for_the_machines_size_and_one_that_does_not_answer_is_skipped(others, capsys):
    others(big=answers(-3, 32), small=answers(-2, 4), gone="sleep 30", broken="exit 255")
    best = machines.pick()
    assert (best.name, best.load, best.cpu) == ("small", -0.5, "ryzen-9600x")
    said = capsys.readouterr().err
    assert "gone did not answer in 1 s, skipped" in said and "broken did not answer" in said
    assert "running on small" in said and "big -0.09" in said and "here " in said


def test_a_named_machine_is_the_one_even_when_busy(others):
    others(tower=answers(90, 4, running=1), gone="exit 255")
    assert machines.pick("tower").name == "tower"
    assert machines.pick("here").name == "here"
    with pytest.raises(SystemExit):
        machines.pick("gone")
    with pytest.raises(SystemExit, match="known: here, tower, gone"):
        machines.pick("elsewhere")


def test_with_no_setting_it_runs_here_and_says_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert machines.pick().name == "here"
    assert capsys.readouterr().err == ""


def _sent(root: Path, commit: str | None) -> dict[str, str]:
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w") as archive:
        machines._tree(root, commit, archive, "js/")
    held.seek(0)
    with tarfile.open(fileobj=held) as archive:
        assert all(m.uname == "" or commit for m in archive)
        return {m.name: archive.extractfile(m).read().decode() for m in archive if m.isreg()}


def test_what_is_sent_is_the_commit_or_the_checkout_as_it_is(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                       capture_output=True)

    git("init", "-q")
    for name, text in {"a.py": "one", "b.py": "two", ".gitignore": "junk\n"}.items():
        (tmp_path / name).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "first")
    (tmp_path / "a.py").write_text("changed")
    (tmp_path / "b.py").unlink()
    (tmp_path / "new.py").write_text("new")
    (tmp_path / "junk").write_text("junk")
    assert _sent(tmp_path, "HEAD") == {"js/a.py": "one", "js/b.py": "two", "js/.gitignore": "junk\n"}
    assert _sent(tmp_path, None) == {"js/a.py": "changed", "js/new.py": "new", "js/.gitignore": "junk\n"}


def test_a_run_stops_when_what_started_it_is_gone(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("JS_")}
    env["JSMARK_WORK"] = str(tmp_path)
    done = subprocess.run([sys.executable, str(ROOT / "bench" / "jsmark" / "run.py"), "--tied", "--mark", "cli"],
                          env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 1 and "Traceback" not in done.stderr and "run 1" not in done.stderr


def test_the_meter_leaves_out_what_the_benchmark_used(monkeypatch):
    machine_time = iter([(100.0, 1000.0), (160.0, 1200.0), (170.0, 1400.0)])
    own = iter([(5.0, 1.0, 0.0, 0.0, 0.0), (7.0, 1.0, 20.0, 8.0, 0.0), (8.0, 1.0, 25.0, 9.0, 0.0)])
    services = iter([3.0, 13.0, 13.0])
    monkeypatch.setattr(load, "machine_seconds", lambda: next(machine_time))
    monkeypatch.setattr(load.os, "times", lambda: next(own))
    monkeypatch.setattr(load, "process_seconds", lambda pid: next(services))
    meter = load.Meter([42])
    assert meter.share() == pytest.approx(0.10)       # 60 s spent, 40 of them its own, of 200
    assert meter.share() == pytest.approx(0.015)
    assert load.summary({"tool": [0.02, 0.3], "cli": [0.01]}) == {"highest": 0.3, "noisy": True,
                                                                   "runs": {"tool": [0.02, 0.3], "cli": [0.01]}}
    assert not load.summary({"tool": [0.05]})["noisy"]
    assert load.quietest([0.02, 0.6, 0.03, 0.01], 2) == [0, 3]
