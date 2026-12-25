"""Deterministic CLI repetition checks with real harmless child processes."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from js.loop_controller import _stop_child, child_argv, parse_limit


def _ended(pid: int) -> bool:
    """Whether the process is gone or a zombie, in one read: it may go at any moment."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


def test_limit_and_argv_contract():
    assert parse_limit("10") == (10, None)
    assert parse_limit("45M") == (None, 2700)
    assert parse_limit("3h") == (None, 10800)
    assert parse_limit("") == (None, None)
    assert child_argv(["-C", "/tmp", "--loop", "10", "-m", "sol", "--extra", "x=y"]) == [
        "-C", "/tmp", "-m", "sol", "--extra", "x=y",
    ]
    assert child_argv(["--bench", "any-agent", "--loop=45M"]) == ["--bench", "any-agent"]
    assert child_argv(["--loop", "10", "-p", "--loop"]) == ["-p"]
    assert child_argv(["-p", "--loop", "--loop", "10"]) == ["-p"]
    assert child_argv(["--loop", "10", "--", "--loop", "45M"]) == ["--", "--loop", "45M"]
    assert child_argv(["-p", "--loop"]) == ["-p"]


def test_count_runs_real_fresh_children(tmp_path: Path):
    output = tmp_path / "turns"
    child = ("import os,sys;"
             "f=open(sys.argv[1],'a');f.write(str(os.getpid())+' '+os.getcwd()+'\\n');f.close()")
    controller = ("import sys;from js.loop_controller import run;"
                  "sys.exit(run(['--loop','3','--extra','x=y'],'3',bench=None,prompt='task',"
                  "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2]]))")
    result = subprocess.run([sys.executable, "-c", controller, child, str(output)],
                            cwd=tmp_path, input=b"", capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()
    rows = output.read_text().splitlines()
    assert len(rows) == 3
    assert len({row.split()[0] for row in rows}) == 3
    assert all(row.split(" ", 1)[1] == str(tmp_path) for row in rows)

    pipe_output = tmp_path / "pipe"
    pipe_child = ("import pathlib,sys;"
                  "pathlib.Path(sys.argv[1]).write_text(sys.stdin.read()+'\\n'+str(sys.argv[2:]))")
    pipe_controller = ("import sys;from js.loop_controller import run;"
                       "sys.exit(run(['--loop','1'],'1',bench=None,prompt=None,"
                       "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2]]))")
    result = subprocess.run([sys.executable, "-c", pipe_controller, pipe_child, str(pipe_output)],
                            cwd=tmp_path, input=b"meaningful pipe", capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()
    assert pipe_output.read_text() == "meaningful pipe\n[]"


def test_a_login_one_run_found_limited_is_asked_by_no_later_run(tmp_path: Path):
    child = ("import sys;from js import loop_controller as l,model_roles as m;l.claim_child();"
             "open(sys.argv[1],'a').write('refused ' if m.limited else 'asked ');"
             "m.limited['Claude','http://gate']='429'")
    controller = ("import sys;from js.loop_controller import run;"
                  "sys.exit(run([],'3',bench=None,prompt='task',"
                  "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2]]))")
    subprocess.run([sys.executable, "-c", controller, child, str(tmp_path / "runs")], input=b"", timeout=30, check=True)
    assert (tmp_path / "runs").read_text() == "asked refused refused "


def test_interrupt_reaps_owned_sleep_child(tmp_path: Path):
    pid_path = tmp_path / "pid"
    child = ("import os,sys,time;"
             "open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(30)")
    controller = ("import sys;from js.loop_controller import run;"
                  "sys.exit(run(['--loop','10'],'10',bench=None,prompt='task',"
                  "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2]]))")
    parent = subprocess.Popen([sys.executable, "-c", controller, child, str(pid_path)],
                              cwd=tmp_path, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_path.exists()
        child_pid = int(pid_path.read_text())
        os.kill(parent.pid, signal.SIGINT)
        assert parent.wait(timeout=10) == 130
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("owned child survived Ctrl-C")
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_interrupt_reaps_detached_capped_child(tmp_path: Path):
    pid_path = tmp_path / "detached.pid"
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import os,sys,time\nopen(sys.argv[1],'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    shell_body = " ".join(shlex.quote(part) for part in (sys.executable, str(sleeper), str(pid_path)))
    js_child = ("import sys;from js.promptexpand import expand_prompt;"
                "expand_prompt('!{sh '+sys.argv[1]+'}',allow_code=True,timeout_s=30)")
    controller = ("import sys;from js.loop_controller import run;"
                  "sys.exit(run(['--loop','10'],'10',bench=None,prompt='task',"
                  "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2]]))")
    parent = subprocess.Popen([sys.executable, "-c", controller, js_child, shell_body],
                              cwd=tmp_path, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_path.exists(), parent.stderr.read().decode() if parent.poll() is not None else ""
        detached_pid = int(pid_path.read_text())
        os.kill(parent.pid, signal.SIGINT)
        assert parent.wait(timeout=10) == 130
        try:
            os.kill(detached_pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("detached capped child survived Ctrl-C")
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_stop_child_reaps_residual_process_group_member(tmp_path: Path):
    pid_path = tmp_path / "residual.pid"
    residual = ("import os,signal,sys,time;"
                "signal.signal(signal.SIGINT,signal.SIG_IGN);"
                "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                "open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(30)")
    leader = ("import subprocess,sys,time;"
              "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]);"
              "time.sleep(30)")
    child = subprocess.Popen([sys.executable, "-c", leader, residual, str(pid_path)],
                             cwd=tmp_path, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_path.exists()
        residual_pid = int(pid_path.read_text())
        _stop_child(child)
        deadline = time.monotonic() + 2
        while not _ended(residual_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _ended(residual_pid)
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGHUP], ids=["term", "hup"])
def test_a_loop_told_to_end_ends_its_run(tmp_path: Path, sent):
    pid_path = tmp_path / "pid"
    controller = ("import signal,sys;signal.signal(signal.SIGHUP,signal.SIG_DFL);"  # `nohup` has it ignored
                  "from js.loop_controller import run;"
                  "sys.exit(run(['--loop','2'],'2',prompt='task',"
                  "child_command=['sh','-c','echo $$ > new; mv new pid; exec sleep 30']))")
    parent = subprocess.Popen([sys.executable, "-c", controller], cwd=tmp_path, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        run_pid = int(pid_path.read_text())
        os.kill(parent.pid, sent)
        assert parent.wait(timeout=10) == 130
        assert _ended(run_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_interrupt_kills_detached_group_when_js_ignores_signals(tmp_path: Path):
    pid_path = tmp_path / "detached-resistant.pid"
    detached = ("import os,signal,sys,time;"
                "signal.signal(signal.SIGINT,signal.SIG_IGN);"
                "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                "open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(30)")
    js_child = ("import signal,sys,time;from js.capped_process import start_capped;"
                "signal.signal(signal.SIGINT,signal.SIG_IGN);"
                "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                "start_capped([sys.executable,'-c',sys.argv[1],sys.argv[2]], None,cwd=None,cap=1024);"
                "time.sleep(30)")
    controller = ("import sys;from js.loop_controller import run;"
                  "sys.exit(run(['--loop','10'],'10',bench=None,prompt='task',"
                  "child_command=[sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]]))")
    parent = subprocess.Popen([sys.executable, "-c", controller, js_child, detached, str(pid_path)],
                              cwd=tmp_path, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_path.exists(), parent.stderr.read().decode() if parent.poll() is not None else ""
        detached_pid = int(pid_path.read_text())
        os.kill(parent.pid, signal.SIGINT)
        assert parent.wait(timeout=12) == 130
        deadline = time.monotonic() + 2
        while not _ended(detached_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _ended(detached_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_registered_loop_failure_limit_stops_without_another_child(monkeypatch):
    from types import SimpleNamespace

    from js import loop_controller

    calls = []

    def start(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(communicate=lambda **kw: None, returncode=7)

    monkeypatch.setattr(loop_controller.subprocess, "Popen", start)
    monkeypatch.setattr(loop_controller.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(loop_controller.time, "sleep", lambda _delay: None)
    assert loop_controller.run([], "", bench=None, prompt="work", settings={"LOOP_FAILURES_MAX": 1}) == 7
    assert len(calls) == 1


def _children(monkeypatch, codes):
    from types import SimpleNamespace

    from js import loop_controller

    codes = iter(codes)
    calls = []

    def start(command, **kwargs):
        calls.append((command, "JS_LOOP_CHILD" in kwargs["env"]))
        return SimpleNamespace(communicate=lambda **kw: None, returncode=next(codes))

    monkeypatch.setattr(loop_controller.subprocess, "Popen", start)
    monkeypatch.setattr(loop_controller.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    return loop_controller, calls


def test_halt_exit_ends_a_loop_with_success(monkeypatch):
    loop_controller, calls = _children(monkeypatch, [0, loop_controller_codes()[0], loop_controller_codes()[1], 0])
    assert loop_controller.run([], "", bench=None, prompt="work", settings={}) == 0
    assert len(calls) == 3
    assert all(marked_as_child for _command, marked_as_child in calls)


def test_a_loop_started_by_the_word_ends_with_the_run_that_does_not_ask_again(monkeypatch):
    loop_exit = loop_controller_codes()[0]
    loop_controller, calls = _children(monkeypatch, [loop_exit, loop_exit, 0, loop_exit])
    assert loop_controller.run(["-a", "ralph"], "", bench=None, prompt=None, settings={}, while_looping=True) == 0
    assert [command[-2:] for command, _marker in calls] == [["-a", "ralph"]] * 3


def loop_controller_codes():
    from js import loop_controller
    return loop_controller.LOOP_EXIT, loop_controller.HALT_EXIT
