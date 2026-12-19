"""The REPL's hub for worker processes (`js.worker_hub`), with real worker
processes (`tests/fake_worker_entry.py`, a scripted model): a worker
attaches with its token and returns its result, a stranger's hello is
refused, a cancelled worker ends within its grace, one that ignores cancel
and SIGTERM is SIGKILLed with the daemon it started, and a socket path too
long to bind falls back."""

import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest
import turn_driver

from js import child_run, cli_options, config, config_wire, worker_hub, worker_wire as wire
from js.toolkit import task_jobs

FAKE = (sys.executable, "-I", str(Path(__file__).with_name("fake_worker_entry.py")))
TIMEOUT = 30


def payload(tmp_path: Path, *steps: dict, mode: str = "model") -> dict:
    """A worker's payload: this process's bootstrap, an offline Config and
    the model script ``steps``."""
    script = tmp_path / f"script-{time.monotonic_ns()}.json"
    script.write_text(json.dumps({"calls": list(steps)}))
    boot = child_run.payload(config.InvocationSources(), cli_options.RunOptions(), {}, dict(os.environ))
    return {**boot, "mode": mode, "cfg": config_wire.encode(turn_driver.config(tmp_path)),
            "fake_script": str(script)}


def gone(pid: int) -> bool:
    """Whether ``pid`` has ended (a zombie has ended too)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


async def until(check, what: str, timeout: float = TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"waited {timeout}s for {what}")
        await asyncio.sleep(0.02)


def hub_run(tmp_path, scenario, *, room=None, **kwargs):
    """What ``scenario`` returns run on a started hub for ``room`` (by
    default ``tmp_path/room``) with fake workers; the hub is closed after."""
    async def main():
        hub = worker_hub.Hub(room or tmp_path / "room", argv=FAKE, **kwargs)
        await hub.start()
        try:
            return await asyncio.wait_for(scenario(hub), TIMEOUT)
        finally:
            await hub.close()

    return asyncio.run(main())


def test_a_worker_attaches_and_its_result_comes_back(tmp_path):
    async def scenario(hub):
        result = await hub.run(payload(tmp_path, {"text": "scripted answer"}), cwd=tmp_path,
                               log=tmp_path / "chat" / "worker.log")
        # It exits once the hub has acked its result.
        await until(lambda: not hub.workers, "the worker to exit")
        return result

    assert hub_run(tmp_path, scenario) == "scripted answer"
    assert (tmp_path / "chat" / "worker.log").read_text().startswith("== ")


def test_the_socket_is_this_users_alone_and_goes_with_the_hub(tmp_path):
    async def scenario(hub):
        return hub.path, hub.path.stat().st_mode & 0o777

    path, mode = hub_run(tmp_path, scenario)

    assert path == tmp_path / "room" / "hub.sock"
    assert mode == 0o600
    assert not path.exists()


def test_a_mode_the_worker_lacks_and_a_worker_that_dies_come_back_as_failures(tmp_path):
    async def scenario(hub):
        lacking = await hub.run(payload(tmp_path, mode="nonesuch"), cwd=tmp_path, log=tmp_path / "a.log")
        died = await hub.run(payload(tmp_path, {"exit": 7}), cwd=tmp_path, log=tmp_path / "b.log")
        return lacking, died

    lacking, died = hub_run(tmp_path, scenario)

    assert lacking == task_jobs.WorkerFailure(
        "ERROR the worker process has no mode 'nonesuch' (it has: model)")
    assert isinstance(died, task_jobs.WorkerFailure)
    assert "exited with code 7 before its result; see " + str(tmp_path / "b.log") in died.text


@pytest.mark.parametrize("hello", [
    {"t": "hello", "token": "not-the-token", "pid": 1, "proto": wire.PROTO},
    {"t": "hello", "token": None, "pid": 1, "proto": wire.PROTO},
    {"t": "status"},
])
def test_a_hello_without_a_live_workers_token_is_refused(tmp_path, hello):
    async def scenario(hub):
        reader, writer = await asyncio.open_unix_connection(str(hub.path))
        writer.write(wire.encode(hello))
        await writer.drain()
        answer = await reader.read()
        writer.close()
        return [json.loads(line) for line in answer.splitlines()]

    answer = hub_run(tmp_path, scenario)

    assert [message["t"] for message in answer] == ["refused"]


def test_a_live_workers_token_is_refused_once_it_is_attached_or_on_another_protocol(tmp_path):
    async def scenario(hub):
        worker = await hub.spawn(payload(tmp_path, {"sleep": 60}), cwd=tmp_path, log=tmp_path / "w.log")
        await worker.attached.wait()
        answers = []
        for proto in (wire.PROTO, wire.PROTO + 1):
            reader, writer = await asyncio.open_unix_connection(str(hub.path))
            writer.write(wire.encode({"t": "hello", "token": worker.token, "pid": 1, "proto": proto}))
            await writer.drain()
            answers.append(json.loads(await reader.read()))
            writer.close()
        await worker.stop()
        return answers

    answers = hub_run(tmp_path, scenario)

    assert answers == [{"t": "refused", "why": "that worker is attached already"},
                       {"t": "refused", "why": f"protocol {wire.PROTO + 1} is not one this hub speaks (1..1)"}]


def test_a_cancelled_worker_ends_within_its_grace(tmp_path):
    log = tmp_path / "w.log"

    async def scenario(hub):
        run = asyncio.create_task(hub.run(payload(tmp_path, {"sleep": 120}), cwd=tmp_path, log=log))
        await until(lambda: hub.workers and hub.workers[0].attached.is_set(), "the worker to attach")
        worker = hub.workers[0]
        started = time.monotonic()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        return worker, time.monotonic() - started

    worker, took = hub_run(tmp_path, scenario, grace=5)

    assert worker.exited.result() == 0
    assert took < 5
    assert "cancelled by the hub" in log.read_text()
    assert "SIGTERM" not in log.read_text()


def test_a_worker_that_ignores_cancel_is_killed_with_its_daemon(tmp_path):
    log = tmp_path / "w.log"
    pid_file = tmp_path / "daemon.pid"
    step = {"ignore_cancel": True, "ignore_term": True, "spawn": ["sleep", "300"], "pid_file": str(pid_file)}

    async def scenario(hub):
        worker = await hub.spawn(payload(tmp_path, step), cwd=tmp_path, log=log)
        await until(pid_file.exists, "the daemon to start")
        daemon = int(pid_file.read_text())
        assert os.getsid(daemon) != os.getsid(worker.pid)
        code = await worker.stop()
        await until(lambda: gone(daemon), "the daemon to be killed", timeout=5)
        return worker, code

    worker, code = hub_run(tmp_path, scenario, grace=0.5, term_wait=0.5)

    assert code == -9
    assert gone(worker.pid)
    text = log.read_text()
    assert "cancel ignored" in text
    assert "did not end within 0.5s of cancel: SIGTERM" in text
    assert "did not end within 0.5s of SIGTERM: SIGKILL" in text


@pytest.fixture
def long_room(tmp_path):
    """A room whose ``hub.sock`` is too long a path to bind."""
    room = tmp_path / ("r" * 120)
    assert len(os.fsencode(room / "hub.sock")) > worker_hub.SUN_PATH_MAX
    with pytest.raises(OSError), socket.socket(socket.AF_UNIX) as probe:
        probe.bind(str(room / "hub.sock"))
    return room


def fallback_run(tmp_path, room):
    """The socket path, its mode and a fake worker's result through a hub
    for ``room``; the socket is gone once the hub has closed."""
    async def scenario(hub):
        result = await hub.run(payload(tmp_path, {"text": "through the fallback"}), cwd=tmp_path,
                               log=tmp_path / "w.log")
        return hub.path, hub.path.stat().st_mode & 0o777, result

    path, mode, result = hub_run(tmp_path, scenario, room=room)
    assert not path.exists()
    return path, mode, result


def test_a_socket_path_too_long_to_bind_falls_back_to_the_runtime_dir(tmp_path, long_room, monkeypatch):
    # The runtime dir conftest gives a test can itself be too long, under xdist.
    runtime = Path(tempfile.mkdtemp(prefix="jsrt-"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    try:
        path, mode, result = fallback_run(tmp_path, long_room)
        assert path.parent == runtime
        assert path.name.startswith(f"js-hub-{os.getpid()}")
        assert (mode, result) == (0o600, "through the fallback")
        assert list(runtime.iterdir()) == []
    finally:
        runtime.rmdir()


def test_with_no_runtime_dir_to_fall_back_to_the_socket_gets_a_directory_of_its_own(tmp_path, long_room,
                                                                                     monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR")

    path, mode, result = fallback_run(tmp_path, long_room)

    assert path.parent.parent == Path(tempfile.gettempdir())
    assert path.parent.name.startswith("js-hub-")
    assert (mode, result) == (0o600, "through the fallback")
    assert not path.parent.exists()


def test_the_real_entry_starts_and_says_what_it_cannot_run(tmp_path):
    async def scenario(hub):
        no_mode = await hub.run(payload(tmp_path, mode="task"), cwd=tmp_path, log=tmp_path / "a.log")
        broken = {key: value for key, value in payload(tmp_path).items() if key != "cfg"}
        no_cfg = await hub.run(broken, cwd=tmp_path, log=tmp_path / "b.log")
        return no_mode, no_cfg

    async def main():
        hub = worker_hub.Hub(tmp_path / "room")
        assert hub.argv == (sys.executable, "-I", "-m", "js.worker_main")
        await hub.start()
        try:
            return await asyncio.wait_for(scenario(hub), TIMEOUT)
        finally:
            await hub.close()

    no_mode, no_cfg = asyncio.run(main())

    assert no_mode == task_jobs.WorkerFailure("ERROR the worker process has no mode 'task' (it has: none yet)")
    assert no_cfg == task_jobs.WorkerFailure("ERROR the worker process could not start: KeyError: 'cfg'")
    assert "KeyError: 'cfg'" in (tmp_path / "b.log").read_text()


def test_a_worker_stopped_before_its_hello_is_not_waited_for(tmp_path):
    log = tmp_path / "w.log"

    async def scenario(hub):
        worker = await hub.spawn(payload(tmp_path, {"sleep": 60}), cwd=tmp_path, log=log)
        started = time.monotonic()
        code = await worker.stop()
        return worker, code, time.monotonic() - started

    worker, code, took = hub_run(tmp_path, scenario, grace=5)

    assert not worker.attached.is_set()
    assert code == -15
    assert took < 2
    assert "stopped before it said hello: SIGTERM" in log.read_text()
