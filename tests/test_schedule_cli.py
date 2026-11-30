"""`js schedule`: a daily job on the systemd user manager or in the crontab,
found again by the listing and by --remove. PATH holds only fake `systemctl`,
`crontab` and `uv`, so nothing reaches this machine's own."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from js import cli, entry, paths, schedule_cli

MARKER = schedule_cli.LAUNCHER_MARKER.decode()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A bin directory that is the whole PATH, a js launcher, and the state
    the fakes keep."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("PATH", str(fake))
    monkeypatch.setenv("FAKE_STATE", str(state))
    js = Path.home() / ".local" / "bin" / "js"
    js.parent.mkdir(parents=True)
    js.write_text(f"#!/bin/sh\n{MARKER} in /src.\n")
    uv_dir = tmp_path / "odd place" / "bin"
    uv_dir.mkdir(parents=True)
    _script(uv_dir / "uv", "exit 0")
    monkeypatch.setenv("PATH", f"{fake}:{uv_dir}")
    monkeypatch.setenv("JS_HOME", str(paths.default_home()))
    return {"bin": fake, "state": state, "js": js, "uv_dir": uv_dir}


def _js(*args: str, home: Path | None = None) -> int:
    """`js schedule ...` on `home`, the default home when None."""
    return cli.main(["--home", str(home or paths.default_home()), "schedule", *args])


def _script(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def _systemd(machine, *, up: bool = True) -> None:
    _script(machine["bin"] / "systemctl", f"""
printf '%s\\n' "$*" >> "$FAKE_STATE/systemctl.log"
case "$*" in
  *show-environment*) exit {0 if up else 1} ;;
  *NextElapseUSecRealtime*) echo "Sat 2026-11-28 05:04:00 CET" ;;
esac
exit 0""")


def _cron(machine, *, table: bytes | None = None, broken: bool = False,
          missing: str = "no crontab for someone") -> Path:
    stored = machine["state"] / "crontab"
    if table is not None:
        stored.write_bytes(table)
    list_failure = 'echo "crontab: cannot read" >&2; exit 1' if broken else \
        f'echo "{missing}" >&2; exit 1'
    _script(machine["bin"] / "crontab", f"""
case "$1" in
  -l) if [ -f "$FAKE_STATE/crontab" ]; then /bin/cat "$FAKE_STATE/crontab"; else {list_failure}; fi ;;
  -) /bin/cat > "$FAKE_STATE/crontab"; echo x >> "$FAKE_STATE/writes" ;;
  *) exit 2 ;;
esac""")
    return stored


def _calls(machine) -> list[str]:
    log = machine["state"] / "systemctl.log"
    return log.read_text().splitlines() if log.exists() else []


def _units() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def test_systemd_schedule_writes_the_pair_and_enables_the_timer(machine):
    _systemd(machine)
    assert _js("rotate", "--at", "04:30") == 0
    service = (_units() / "js-rotate.service").read_text()
    timer = (_units() / "js-rotate.timer").read_text()
    assert f"ExecStart={machine['js']} rotate\n" in service
    assert str(machine["uv_dir"]) in service
    assert "OnCalendar=*-*-* 04:30:00" in timer
    assert "Persistent=true" in timer
    calls = _calls(machine)
    assert "--user enable js-rotate.timer" in calls
    assert "--user restart js-rotate.timer" in calls


def test_systemd_schedule_twice_leaves_one_pair(machine):
    _systemd(machine)
    assert _js("rotate") == 0
    assert _js("rotate", "--at", "06:00") == 0
    assert sorted(p.name for p in _units().iterdir()) == ["js-rotate.service", "js-rotate.timer"]
    assert "06:00:00" in (_units() / "js-rotate.timer").read_text()


def test_systemd_listing_and_remove(machine, capsys):
    _systemd(machine)
    assert _js("rotate") == 0
    capsys.readouterr()
    assert _js() == 0
    out = capsys.readouterr().out
    assert "rotate" in out and "systemd" in out and "2026-11-28 05:04" in out
    assert _js("--remove", "rotate") == 0
    assert not list(_units().iterdir())
    assert "--user disable --now js-rotate.timer" in _calls(machine)
    capsys.readouterr()
    assert _js() == 0
    assert "rotate" not in capsys.readouterr().out


@pytest.mark.parametrize("timer_missing", [False, True])
def test_systemd_removal_clears_enablement_even_without_the_timer_file(machine, monkeypatch, timer_missing):
    _systemd(machine)
    timer = _units() / "js-rotate.timer"
    enabled = _units() / "timers.target.wants" / timer.name
    original = schedule_cli._run

    def manage_enablement(argv, **kwargs):
        result = original(argv, **kwargs)
        if argv == ["systemctl", "--user", "enable", timer.name]:
            enabled.parent.mkdir()
            enabled.symlink_to(timer)
        if argv == ["systemctl", "--user", "disable", "--now", timer.name]:
            enabled.unlink()
        return result

    monkeypatch.setattr(schedule_cli, "_run", manage_enablement)
    assert _js("rotate") == 0
    assert enabled.is_symlink()
    if timer_missing:
        timer.unlink()
        assert not enabled.exists()

    calls = len(_calls(machine))
    assert _js("--remove", "rotate") == 0
    assert not enabled.is_symlink()
    assert not timer.exists()
    assert not timer.with_suffix(".service").exists()
    assert _calls(machine)[calls:] == [
        "--user disable --now js-rotate.timer",
        "--user daemon-reload",
    ]


@pytest.mark.parametrize("enabled_at_start", [True, False])
@pytest.mark.parametrize("stop_status", [0, 5, 1])
def test_service_only_removal_retries_after_enablement_disappears(
        machine, monkeypatch, enabled_at_start, stop_status):
    _systemd(machine)
    assert _js("rotate") == 0
    timer = _units() / "js-rotate.timer"
    service = timer.with_suffix(".service")
    timer.unlink()
    enabled = _units() / "timers.target.wants" / timer.name
    if enabled_at_start:
        enabled.parent.mkdir()
        enabled.symlink_to(timer)

    original = schedule_cli._run

    def manager(argv, **kwargs):
        if argv[2] == "disable":
            if enabled.is_symlink():
                enabled.unlink()
                return subprocess.CompletedProcess(argv, 1, b"", b"implicit reload failed")
            return subprocess.CompletedProcess(argv, 1, b"", b"unit file does not exist")
        if argv[2] == "stop":
            return subprocess.CompletedProcess(argv, stop_status, b"", b"stop result")
        return original(argv, **kwargs)

    monkeypatch.setattr(schedule_cli, "_run", manager)
    if enabled_at_start:
        assert _js("--remove", "rotate") == 1
        assert service.exists() and not enabled.is_symlink()
    assert _js("--remove", "rotate") == (1 if stop_status == 1 else 0)
    assert service.exists() == (stop_status == 1)
    if stop_status != 1:
        assert _calls(machine)[-1] == "--user daemon-reload"


@pytest.mark.parametrize("command", ["disable", "daemon-reload"])
def test_systemd_remove_reports_manager_failure(machine, monkeypatch, capsys, command):
    _systemd(machine)
    assert _js("rotate") == 0
    before = {unit.name: unit.read_bytes() for unit in _units().iterdir()}
    original = schedule_cli._run

    def fail_removal(argv, **kwargs):
        if argv[:3] == ["systemctl", "--user", command]:
            return subprocess.CompletedProcess(argv, 1, b"", b"manager refused the operation")
        return original(argv, **kwargs)

    monkeypatch.setattr(schedule_cli, "_run", fail_removal)
    capsys.readouterr()
    assert _js("--remove", "rotate") == 1
    assert "manager refused the operation" in capsys.readouterr().err
    if command == "disable":
        assert {unit.name: unit.read_bytes() for unit in _units().iterdir()} == before
    else:
        assert not (_units() / "js-rotate.timer").exists()
        assert not (_units() / "js-rotate.service").exists()
        assert _js("--remove", "rotate") == 1
    calls = len(_calls(machine))
    monkeypatch.setattr(schedule_cli, "_run", original)
    assert _js("--remove", "rotate") == 0
    assert "--user daemon-reload" in _calls(machine)[calls:]
    assert not list(_units().iterdir())


def test_a_hand_made_pair_is_adopted(machine):
    _systemd(machine)
    _units().mkdir(parents=True)
    (_units() / "js-rotate.timer").write_text("[Timer]\nOnCalendar=*-*-* 05:00:00\n")
    (_units() / "js-rotate.service").write_text("[Service]\nExecStart=%h/.local/bin/js --rotate\n")
    [(job, unit)] = schedule_cli.systemd_jobs()
    assert (job.name, unit, job.home) == ("rotate", "js-rotate", paths.default_home().resolve())
    assert _js("rotate") == 0
    assert sorted(p.name for p in _units().iterdir()) == ["js-rotate.service", "js-rotate.timer"]
    assert _js("--remove", "rotate") == 0
    assert not list(_units().iterdir())


def test_another_home_has_its_own_units_and_passes_home(machine, tmp_path):
    _systemd(machine)
    other = tmp_path / "second home"
    assert _js("rotate") == 0
    assert _js("rotate", home=other) == 0
    timers = sorted(p.name for p in _units().glob("*.timer"))
    assert len(timers) == 2 and "js-rotate.timer" in timers
    [service] = [p for p in _units().glob("js-rotate-*.service")]
    assert f'"{other}"' in service.read_text()
    assert "--home" not in (_units() / "js-rotate.service").read_text()
    homes = {job.home for job, _ in schedule_cli.systemd_jobs()}
    assert homes == {paths.default_home().resolve(), other.resolve()}
    assert _js("--remove", "rotate", home=other) == 0
    assert sorted(p.name for p in _units().iterdir()) == ["js-rotate.service", "js-rotate.timer"]


def test_systemd_wins_over_cron(machine):
    _systemd(machine)
    stored = _cron(machine)
    assert _js("rotate") == 0
    assert (_units() / "js-rotate.timer").exists()
    assert not stored.exists()


USER_TABLE = (b"# my jobs\r\n"
              b"MAILTO=me\n"
              b"0 3 * * * date +\\%F >> ~/x.log\n"
              b"15 4 * * * /home/me/.local/bin/js rotate\n"
              b"\xff\xfe odd bytes\n"
              b"@reboot sleep 1")


def test_cron_schedule_keeps_other_lines_byte_for_byte(machine):
    stored = _cron(machine, table=USER_TABLE)
    _systemd(machine, up=False)
    assert _js("rotate", "--at", "5:07") == 0
    after = stored.read_bytes()
    assert after.startswith(USER_TABLE + b"\n")
    [line] = after[len(USER_TABLE) + 1:].splitlines()
    assert line.startswith(b"7 5 * * * ")
    assert shlex.quote(str(machine["js"])).encode() + b" rotate" in line
    assert str(machine["uv_dir"]).encode() in line
    assert _js("rotate") == 0
    assert _js("--remove", "rotate") == 0
    assert stored.read_bytes() == USER_TABLE + b"\n"


def test_cron_schedule_is_idempotent_and_listed(machine, capsys):
    stored = _cron(machine)
    assert _js("rotate") == 0
    first = stored.read_bytes()
    assert _js("rotate") == 0
    assert stored.read_bytes() == first
    assert (machine["state"] / "writes").read_text().count("x") == 1
    assert (paths.default_home() / "var" / "log" / "schedule").is_dir()
    capsys.readouterr()
    assert _js() == 0
    out = capsys.readouterr().out
    assert "rotate" in out and "cron" in out and "05:00" in out


def test_cron_remove_when_nothing_is_there_writes_nothing(machine):
    stored = _cron(machine, table=USER_TABLE)
    assert _js("--remove", "rotate") == 0
    assert stored.read_bytes() == USER_TABLE
    assert not (machine["state"] / "writes").exists()


def test_cron_carries_home_and_keeps_homes_apart(machine, tmp_path):
    stored = _cron(machine)
    other = tmp_path / "home%2"
    assert _js("rotate") == 0
    assert _js("rotate", home=other) == 0
    lines = stored.read_bytes().splitlines()
    assert len(lines) == 2
    assert b"--home" not in lines[0]
    assert b"--home " + str(other).replace("%", "\\%").encode() + b" rotate" in lines[1]
    assert {job.home for job, _ in schedule_cli.cron_jobs()} == {paths.default_home().resolve(), other.resolve()}
    assert _js("--remove", "rotate") == 0
    [left] = stored.read_bytes().splitlines()
    assert b"--home" in left


def test_unreadable_crontab_is_never_written(machine, capsys):
    stored = _cron(machine, broken=True)
    assert _js("rotate") == 1
    assert not stored.exists()
    assert "rotate" in capsys.readouterr().out


def test_neither_backend_prints_the_line_and_fails(machine, capsys):
    assert _js("rotate", "--at", "03:15") == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("15 3 * * * ")
    assert out.endswith(schedule_cli.Job("rotate", paths.default_home().resolve()).cron_tag())


def test_cleanup_is_refused_without_the_acknowledgement(machine, capsys):
    _systemd(machine)
    stored = _cron(machine)
    assert _js("cleanup") != 0
    assert capsys.readouterr().err.strip()
    assert not _units().exists()
    assert not stored.exists()
    assert _calls(machine) == []


def test_cleanup_with_the_acknowledgement(machine, capsys):
    _systemd(machine)
    assert _js("cleanup", "--allow-unattended-cleanup") == 0
    assert capsys.readouterr().err.strip()
    assert f"ExecStart={machine['js']} cleanup\n" in (_units() / "js-cleanup.service").read_text()
    assert _js("--remove", "cleanup") == 0
    assert not list(_units().iterdir())


def test_a_home_template_replaces_the_stock_one(machine):
    _systemd(machine)
    (paths.default_home() / "etc" / "schedule").mkdir(parents=True)
    (paths.default_home() / "etc" / "schedule" / "timer").write_text("[Timer]\nOnCalendar=weekly ${AT}\n")
    assert _js("rotate") == 0
    assert (_units() / "js-rotate.timer").read_text() == "[Timer]\nOnCalendar=weekly 05:00\n"


def test_an_empty_home_template_is_refused(machine):
    _systemd(machine)
    (paths.default_home() / "etc" / "schedule").mkdir(parents=True)
    (paths.default_home() / "etc" / "schedule" / "service").write_text("")
    assert _js("rotate") == 1
    assert not (_units() / "js-rotate.service").exists()


def test_a_bad_time_is_refused(machine):
    _systemd(machine)
    assert _js("rotate", "--at", "25:00") == 1
    assert not _units().exists()


def test_the_stock_templates_ship():
    for name in ("service", "timer", "cron"):
        assert (paths.defaults_dir() / "schedule" / name).read_text().strip()
    assert os.access(paths.defaults_dir() / "schedule", os.R_OK)


def test_an_unreadable_crontab_leaves_systemd_listing_and_remove_working(machine, capsys):
    _systemd(machine)
    _cron(machine, broken=True)
    assert _js("rotate") == 0
    capsys.readouterr()
    _js()
    assert "systemd" in capsys.readouterr().out
    _js("--remove", "rotate")
    assert not list(_units().iterdir())


def test_busybox_says_no_crontab_its_own_way(machine):
    stored = _cron(machine, missing="crontab: can't open 'someone': No such file or directory")
    assert _js("rotate") == 0
    assert len(stored.read_bytes().splitlines()) == 1


def test_a_cron_template_of_another_shape_is_listed_and_removed(machine, capsys):
    stored = _cron(machine)
    (paths.default_home() / "etc" / "schedule").mkdir(parents=True)
    (paths.default_home() / "etc" / "schedule" / "cron").write_text("@daily ${COMMAND}\n")
    assert _js("rotate") == 0
    assert stored.read_bytes().startswith(b"@daily ")
    capsys.readouterr()
    assert _js() == 0
    assert "rotate" in capsys.readouterr().out
    assert _js("--remove", "rotate") == 0
    assert stored.read_bytes() == b""


def test_the_line_to_add_by_hand_has_its_log_directory(machine):
    assert _js("rotate") == 1
    assert (paths.default_home() / "var" / "log" / "schedule").is_dir()


@pytest.mark.parametrize("prefix", [b"#", b"  \t# "])
def test_commented_cron_job_is_disabled(machine, prefix):
    stored = _cron(machine)
    assert _js("rotate") == 0
    active = stored.read_bytes()
    stored.write_bytes(prefix + active)
    job = schedule_cli.Job("rotate", paths.default_home())

    assert schedule_cli.cron_jobs() == []
    assert not schedule_cli.cron_has(job)
    assert _js() == 0
    assert stored.read_bytes() == prefix + active


@pytest.mark.parametrize("flag", ["-b", "-a"])
@pytest.mark.parametrize("linked", [False, True])
def test_existing_cron_command_can_write_its_log_after_home_replacement(machine, tmp_path, monkeypatch, flag, linked):
    monkeypatch.chdir(tmp_path)
    stored = _cron(machine)
    _script(machine["bin"] / "nice", 'shift 2; exec "$@"')
    _script(machine["js"], f'# {MARKER}\nprintf "%s\\n" "$*"')
    home = paths.default_home()
    if linked:
        target = home / "cron-logs"
        target.mkdir(parents=True)
        log_dir = paths.schedule_logs_dir(home)
        log_dir.parent.mkdir(parents=True)
        log_dir.symlink_to(target, target_is_directory=True)
    assert _js("rotate") == 0
    line = stored.read_bytes()
    job = schedule_cli.Job("rotate", home)
    job.log().write_text("old log")

    assert entry.main(["--home", str(home), "init", flag]) == 0

    assert stored.read_bytes() == line
    command = line.decode().split(None, 5)[5]
    subprocess.run(["/bin/sh", "-c", command], check=True, capture_output=True)
    assert job.log().read_text() == "rotate\n"
