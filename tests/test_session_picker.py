"""The session picker: the js-sessions binary on a real terminal, and how js
opens it and acts on its choice, from a bare `js --session` and from
`/session` in the REPL. Every test runs in the tmp HOME the conftest
installs; the terminal tests run the binary and js on a pty."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
from repl_driver import record_turns, run_async
from test_repl_info_cmds import make_cfg

from js import (
    cli,
    jail,
    memory as M,
    messages as msgs,
    paths,
    repl,
    run_assembly,
    runtime,
    session_binary,
    session_index,
    session_picker,
    session_store,
    session_text,
    settings,
    tool_binaries,
)
from js.session_catalog import first_metadata, record_session_start

ROOT = Path(__file__).resolve().parents[1]
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[=>()][0-9A-Za-z]?")
STAMP = M.stamp_for("claude-sonnet-5-5", "anthropic", None)
FRAME_END = "\x1b[?2026l"
# The REPL asks for bracketed paste as it takes the terminal.
REPL_UP = "\x1b[?2004h"


def _write_session(cwd: Path, agent: str = "defaultagent", words: str = "hello") -> Path:
    cwd.mkdir(parents=True, exist_ok=True)
    path = session_store.claim(session_store.folder_for(cwd), "repl")
    record_session_start(path, cwd=cwd, agent=agent, model="claude-sonnet-5-5", mode="repl")
    M.append_message(path, {"role": "user", "content": words})
    M.append_message(path, {"role": "assistant", "content": "a long enough reply " * 80}, STAMP)
    return path


def _make_agent(name: str) -> None:
    directory = paths.global_agents_dir() / name
    directory.mkdir(parents=True)
    (directory / "01-prompt.md").write_text(name, encoding="utf-8")


def _starts(path: Path) -> list[dict]:
    return [record for line in path.read_text(encoding="utf-8").splitlines()
            if (record := json.loads(line)).get("kind") == "session_metadata"]


class _Pty:
    """A program on a terminal of its own: keys in, what it drew out."""

    def __init__(self, argv: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None,
                 stdin: int | None = None, stdout: int | None = None) -> None:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        self.child = subprocess.Popen(
            argv, stdin=slave if stdin is None else stdin, stdout=slave if stdout is None else stdout, stderr=slave,
            env=env, cwd=cwd, start_new_session=True, preexec_fn=lambda: fcntl.ioctl(2, termios.TIOCSCTTY, 0))
        os.close(slave)
        self.master = master
        self.drawn = bytearray()

    def text(self, start: int = 0) -> str:
        return _ANSI.sub(b"", bytes(self.drawn[start:])).decode("utf-8", "replace")

    def wait_for(self, wanted: str, *, start: int = 0, timeout: float = 30, raw: bool = False) -> None:
        deadline = time.monotonic() + timeout
        while (wanted.encode() not in self.drawn[start:]) if raw else (wanted not in self.text(start)):
            if time.monotonic() > deadline:
                raise AssertionError(f"{wanted!r} never drawn; drew:\n{self.text(start)[-2000:]}")
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.drawn += os.read(self.master, 65536)
                except OSError:
                    raise AssertionError(f"{wanted!r} never drawn before the end") from None

    def press(self, keys: bytes) -> int:
        """Send ``keys``; where what they draw starts."""
        mark = len(self.drawn)
        os.write(self.master, keys)
        return mark

    def finish(self, timeout: float = 30) -> int:
        deadline = time.monotonic() + timeout
        while self.child.poll() is None and time.monotonic() < deadline:
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.drawn += os.read(self.master, 65536)
                except OSError:
                    break
        code = self.child.wait(timeout=max(0.1, deadline - time.monotonic()))
        os.close(self.master)
        return code


@pytest.fixture(params=["js-sessions", "js.session_plain"])
def either(request, monkeypatch):
    """The picker as the binary, and as the Python that runs where there is none."""
    if request.param == "js.session_plain":
        monkeypatch.setattr(session_binary, "command", lambda: [sys.executable, "-P", "-m", request.param])


@pytest.fixture
def home(tmp_path):
    """Two chats in two directories: `zebra` the older, `mother` the newer.
    The picker lists the last written first."""
    settings.bind_live_settings({"SESSION_SORT": "last"})
    zebra = _write_session(tmp_path / "proj" / "zebra", words="the zebra crossing")
    time.sleep(0.01)
    mother = _write_session(tmp_path / "proj" / "mother", agent="research", words="the motherboard died")
    session_index.catch_up()
    return {"zebra": zebra, "mother": mother}


def _pick(*keys: bytes, query: str = "") -> dict:
    """Run the picker binary on a terminal, press `keys` once its list is
    drawn, and return the JSON line it printed."""
    terminal = _Pty([*session_binary.command(), *session_picker.picker_args(Path.cwd(), query)],
                    stdout=subprocess.PIPE)
    terminal.wait_for(FRAME_END, raw=True)
    for key in keys[:-1]:
        # Each key's frame ends with the end of a synchronized update.
        terminal.wait_for(FRAME_END, start=terminal.press(key), raw=True)
    terminal.press(keys[-1])
    assert terminal.finish() == 0
    return json.loads(terminal.child.stdout.read())


def test_the_list_is_newest_first_and_enter_resumes_the_highlighted_session(either, home):
    assert _pick(b"\r") == {"action": "resume", "path": str(home["mother"].resolve()),
                            "cwd": first_metadata(home["mother"])["cwd"], "agent": "research", "jailed": False}
    assert _pick(b"\x1b[B", b"\r")["path"] == str(home["zebra"].resolve())


def test_a_typed_filter_lists_its_hits_and_enter_keeps_it(either, home):
    assert _pick(b"/", b"z", b"e", b"b", b"\r", b"\r")["path"] == str(home["zebra"].resolve())
    assert _pick(b"\r", query="mother")["path"] == str(home["mother"].resolve())


def test_b_lists_the_messages_and_enter_branches_at_the_highlighted_one(either, home):
    found = _pick(b"b", b"g", b"\r")
    first = session_text.parse(home["mother"]).rows()[0]
    assert (found["action"], found["message"], found["message_id"]) == ("branch", first.number, first.id)


@pytest.mark.parametrize("key", [b"q", b"\x1b", b"\x03\x03"])
def test_q_esc_and_ctrl_c_close_with_no_choice(either, home, key):
    assert _pick(key) == {"action": "cancel"}


def test_a_search_typed_while_the_index_catches_up_finds_what_was_said_last(either, home):
    path = home["zebra"]
    M.append_message(path, {"role": "user", "content": "a quagga at last"})
    assert session_index.catch_up_but_grown() == [path.resolve()]
    caught_up, end = os.pipe()
    terminal = _Pty([*session_binary.command(), *session_picker.picker_args(Path.cwd()), "--catching-up"],
                    stdin=caught_up, stdout=subprocess.PIPE)
    os.close(caught_up)
    terminal.wait_for(FRAME_END, raw=True)
    for key in b"/quagga":
        terminal.wait_for(FRAME_END, start=(start := terminal.press(bytes([key]))), raw=True)
    assert "zebra" not in terminal.text(start)
    session_index.catch_up()
    start = len(terminal.drawn)
    os.close(end)
    terminal.wait_for("a quagga at last", start=start)
    terminal.wait_for(FRAME_END, start=terminal.press(b"\r"), raw=True)
    terminal.press(b"\r")
    assert terminal.finish() == 0
    assert json.loads(terminal.child.stdout.read())["path"] == str(path.resolve())


def _js_env(tmp_path: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("JS_")}
    env.update(HOME=str(tmp_path), TERM="xterm-256color", JS_PROVIDER="anthropic", JS_BASE_URL="http://127.0.0.1:9",
               JS_API_KEY="fixture", JS_MODEL_CATALOG_AUTO_REFRESH="off", PYTHONPATH=str(ROOT))
    return env


def test_js_session_resumes_the_session_picked_on_the_terminal(home, tmp_path):
    terminal = _Pty([sys.executable, "-m", "js", "-m", "claude-sonnet-5-5", "--session"],
                    env=_js_env(tmp_path), cwd=tmp_path)
    terminal.wait_for(FRAME_END, raw=True)
    for key in b"/zeb\r":
        terminal.wait_for(FRAME_END, start=terminal.press(bytes([key])), raw=True)
    start = terminal.press(b"\r")
    terminal.wait_for(REPL_UP, start=start, raw=True)
    terminal.press(b"\x04\x04")
    assert terminal.finish() == 0
    resumed = _starts(home["zebra"])
    assert len(resumed) == 2 and resumed[1]["cwd"] == str((tmp_path / "proj" / "zebra").resolve())
    assert len(_starts(home["mother"])) == 1


def test_slash_session_in_the_repl_hands_over_the_terminal_and_switches(home, tmp_path):
    terminal = _Pty([sys.executable, "-m", "js", "-m", "claude-sonnet-5-5"], env=_js_env(tmp_path), cwd=tmp_path)
    terminal.wait_for(REPL_UP, raw=True)
    start = terminal.press(b"/session zebra\r")
    terminal.wait_for(FRAME_END, start=start, raw=True)
    start = terminal.press(b"\r")
    # js starts again in the chosen session, and its screen says so.
    said = max(msgs.RESUMED.text(messages="\0").split("\0"), key=len).strip()
    terminal.wait_for(said, start=start)
    terminal.press(b"\x04\x04")
    assert terminal.finish() == 0
    resumed = _starts(home["zebra"])
    assert len(resumed) == 2 and resumed[1]["agent"] == "defaultagent"
    assert len(_starts(home["mother"])) == 1


# --- what js does with a choice -------------------------------------------------


def _choice(path: Path, cwd: Path, agent: str = "defaultagent", action=session_picker.RESUME, message=None,
            message_id=None, jailed=False) -> session_picker.Choice:
    return session_picker.Choice(action, str(path.resolve()), str(cwd.resolve()), agent, jailed, message,
                                 message_id)


def _repl_cfg(tmp_path, monkeypatch):
    """make_cfg with its agent prompt in place, the working directory `tmp_path`."""
    monkeypatch.chdir(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    return cfg


def test_the_picker_is_given_the_settings_and_the_theme(monkeypatch):
    settings.bind_live_settings({"SESSION_SORT": "turns", "SESSION_HIDDEN_KINDS": ["empty"]})
    args = session_picker.picker_args("/work", "niri")
    given = json.loads(args[args.index("--settings") + 1])
    assert (given["SESSION_SORT"], given["SESSION_HIDDEN_KINDS"]) == ("turns", ["empty"])
    assert set(json.loads(args[args.index("--theme") + 1])) >= {"accent", "ok", "dim", "warn"}
    assert args[args.index("--query") + 1] == "niri" and args[args.index("--home") + 1] == str(paths.home())


def test_without_the_binary_the_picker_lists_and_returns_a_choice(home, monkeypatch, tmp_path):
    monkeypatch.setattr(tool_binaries, "TOOLS_DIR", tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))  # an installed js has its parts there
    assert _pick(b"\x1b[B", b"\r")["path"] == str(home["zebra"].resolve())


def test_slash_session_opens_the_picker_and_a_chosen_session_ends_the_repl_to_switch(tmp_path, monkeypatch):
    _make_agent("research")
    other = _write_session(tmp_path / "other", agent="research")
    opened = {}

    def pick(cwd, query=""):
        opened["query"] = query
        return _choice(other, tmp_path / "other", agent="research")

    monkeypatch.setattr(session_picker, "pick_session", pick)
    cfg = _repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)

    state = run_async(monkeypatch, cfg, ["/session niri", "typed after"], wait=True)

    assert opened["query"] == "niri"
    assert turns == []  # the REPL closed: the line after it never ran
    target = state.switch_session
    assert (target.path, target.agent, target.cwd) == (other.resolve(), "research", str((tmp_path / "other").resolve()))


def test_slash_session_on_the_current_session_or_closed_keeps_the_repl(tmp_path, monkeypatch):
    cfg = _repl_cfg(tmp_path, monkeypatch)
    cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.session_file.write_text("", encoding="utf-8")
    picks = iter([None, _choice(cfg.session_file, tmp_path)])
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": next(picks))
    turns = record_turns(monkeypatch)

    state = run_async(monkeypatch, cfg, ["/session", "/session", "typed after"], wait=True)

    assert len(turns) == 1 and state.switch_session is None


def test_a_branch_choice_creates_the_branch_in_the_parents_folder(tmp_path):
    parent = _write_session(tmp_path / "proj")
    first = session_text.parse(parent).rows()[0]
    target = session_picker.session_target(_choice(parent, tmp_path / "proj", action=session_picker.BRANCH,
                                                    message=first.number, message_id=first.id))
    assert target.path != parent and target.path.parent.parent == parent.parent.parent
    start = first_metadata(target.path)
    assert start["branched_from"] == {"session": session_store.link_name(parent.resolve()), "message": first.id}
    assert [m["role"] for m in M.load_replay_messages(target.path)] == ["user"]
    assert [row.number for row in session_text.parse(target.path).rows()] == [1]


def test_the_switch_reexecs_js_in_the_sessions_dir_with_its_agent(tmp_path, monkeypatch):
    target = session_picker.SessionTarget(tmp_path / "s.jsonl", str(tmp_path), "research")
    ran = {}

    def execv(program, argv):
        ran.update(program=program, argv=argv, cwd=os.getcwd())

    monkeypatch.setattr(cli.os, "execv", execv)
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(Path.cwd())
    repl.exec_session(target)
    assert ran["cwd"] == str(tmp_path)
    assert ran["argv"][ran["argv"].index("--session") + 1] == str(tmp_path / "s.jsonl")
    assert ran["argv"][ran["argv"].index("-a") + 1] == "research"


def test_a_session_started_under_c_resumes_jailed_in_its_dir(tmp_path, monkeypatch):
    path = _write_session(tmp_path / "proj")
    target = session_picker.session_target(_choice(path, tmp_path / "proj", jailed=True))
    assert target.jailed
    ran = {}
    monkeypatch.setattr(cli.os, "execv", lambda program, argv: ran.update(argv=argv))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(Path.cwd())
    repl.exec_session(target)
    assert ran["argv"][ran["argv"].index("-C") + 1] == str((tmp_path / "proj").resolve())


class _Terminal:
    def isatty(self) -> bool:
        return True

    def read(self) -> str:
        return ""


def test_bare_session_needs_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": pytest.fail("opened"))
    assert cli.main(["--session"]) == 2
    assert msgs.SESSIONS_NEEDS_TERMINAL.text() in capsys.readouterr().err


def test_bare_session_closed_with_no_choice_exits_cleanly(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr(sys, "stdout", _Terminal())
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": None)
    assert cli.main(["--session"]) == 0


def test_bare_session_resumes_the_choice_with_its_own_agent_and_dir(tmp_path, monkeypatch):
    _make_agent("research")
    session_dir = tmp_path / "proj"
    path = _write_session(session_dir, agent="research")
    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr(sys, "stdout", _Terminal())
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": _choice(path, session_dir, "research"))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(tmp_path)
    seen = {}

    def config(session, **kwargs):
        seen.update(session=session, agent=kwargs.get("agent_id"), cwd=os.getcwd())
        raise ValueError("stop here")

    monkeypatch.setattr(run_assembly, "from_env", config)
    monkeypatch.setattr(cli, "_warn_missing_binaries", lambda: None)
    assert cli.main(["--session"]) == 2
    assert seen == {"session": str(path.resolve()), "agent": "research", "cwd": str(session_dir.resolve())}


def test_bare_session_enters_the_jail_of_a_session_started_under_c(tmp_path, monkeypatch):
    session_dir = tmp_path / "proj"
    path = _write_session(session_dir)
    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr(sys, "stdout", _Terminal())
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": _choice(path, session_dir, jailed=True))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(tmp_path)
    entered = {}

    def enter(root, **_settings):
        entered["root"] = root
        raise jail.JailError("no bwrap here")

    monkeypatch.setattr(jail, "enter", enter)
    assert cli.main(["--session"]) == 2
    assert entered["root"] == session_dir.resolve()


def test_session_stays_when_the_jail_of_the_chosen_chat_is_gone(tmp_path, monkeypatch, capsys):
    session_dir = tmp_path / "proj"
    path = _write_session(session_dir)
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd, query="": _choice(path, session_dir, jailed=True))
    shutil.rmtree(session_dir)
    monkeypatch.chdir(tmp_path)
    turns = record_turns(monkeypatch)

    state = run_async(monkeypatch, _repl_cfg(tmp_path, monkeypatch), ["/session", "still here"])

    assert state.switch_session is None
    assert msgs.SESSIONS_JAIL_GONE.words(dir=session_dir) in capsys.readouterr().out
    assert [turn.messages[-1]["content"] for turn in turns] == ["still here"]
