"""The session picker's state and keys, and how js opens it: `/session` in
the REPL and a bare `js --session`. The state is driven with `press`; one
test draws the prompt_toolkit layout on a short screen. Every test runs in the tmp HOME the
conftest installs."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from repl_driver import record_turns, run_async
from session_marks import append_compaction_mark
from test_repl_info_cmds import make_cfg

from js import (
    cli,
    jail,
    memory as M,
    messages as msgs,
    repl,
    run_assembly,
    runtime,
    session_index,
    session_picker,
    session_query as Q,
    session_store,
    session_text,
)
from js.session_catalog import first_metadata, record_session_start
from js.session_index import Hit

HOME = "/home/op"
CWD = "/home/op/js"
NOW = datetime(2026, 9, 29, 12, 0).timestamp()


def _ts(*parts: int) -> float:
    return datetime(*parts).timestamp()


def _session(path: str, **fields) -> Q.Session:
    base = dict(agent="defaultagent", cwd=CWD, mode="repl", started=_ts(2026, 9, 29, 8, 0),
                last=_ts(2026, 9, 29, 9, 0), turns=5, messages=12, tool_calls=4, replied=True,
                final_len=2000, models=("deepseek-v4-flash",))
    base.update(fields)
    return Q.Session(path=path, **base)


class _Row:
    def __init__(self, number: int, who: str, text: str) -> None:
        self.number, self.who, self.ts, self.model = number, who, None, None
        self.id = f"id{number}"
        self.text = text

    def heading(self) -> str:
        return self.text


def _picker(sessions, **kwargs) -> session_picker.SessionPicker:
    kwargs.setdefault("rows", lambda path: [_Row(n, "you", f"{path} {n}") for n in (1, 2, 3)])
    return session_picker.SessionPicker(sessions, cwd=CWD, home=HOME, now=NOW, **kwargs)


def _retained(path: str) -> list[dict]:
    """The messages a session file keeps, as the picker's preview reads them."""
    return M.retained_messages(Path(path))


def _listed(picker) -> list[str]:
    return [session.path for session in picker.shown()]


def test_session_picker_accepts_context_keymaps():
    picker = _picker([_session("chosen")], keymaps={"list": {"choose": (("space",),)}})
    assert picker.press("enter") is None
    choice = picker.press(" ")
    assert choice.action == session_picker.RESUME
    assert choice.session.path == "chosen"


def _body_lines(picker) -> list[str]:
    fragments, _ = picker.body()
    return "".join(text for _, text in fragments).split("\n")


def _type(picker, text: str) -> None:
    for char in text:
        picker.press(char)


# --- the default screen ----------------------------------------------------------


def test_the_list_opens_newest_first_across_dirs_and_agents_with_the_cursor_on_the_newest():
    picker = _picker([
        _session("old", started=_ts(2026, 9, 1, 8, 0), cwd="/srv", agent="research"),
        _session("new", started=_ts(2026, 9, 29, 9, 0), cwd=HOME),
        _session("mid", started=_ts(2026, 9, 17, 8, 0)),
    ])
    assert _listed(picker) == ["new", "mid", "old"]
    assert picker.current().path == "new"


def test_rows_from_the_current_dir_carry_the_dot_and_the_cursor_row_the_arrow():
    picker = _picker([
        _session("here", started=_ts(2026, 9, 29, 9, 0)),
        _session("there", started=_ts(2026, 9, 29, 8, 0), cwd="/srv"),
        _session("here2", started=_ts(2026, 9, 29, 7, 0)),
    ])
    lines = _body_lines(picker)
    assert [line[:1] for line in lines[:3]] == [">", " ", "•"]


def test_empty_quick_subagent_and_script_sessions_are_hidden_until_a():
    sessions = [
        _session("normal"),
        _session("empty", replied=False, started=_ts(2026, 9, 29, 7, 0)),
        _session("quick", turns=1, tool_calls=1, final_len=40, started=_ts(2026, 9, 29, 6, 0)),
        _session("child", mode="subagent", started=_ts(2026, 9, 29, 5, 0)),
        _session("commit", mode="commit", started=_ts(2026, 9, 29, 4, 0)),
    ]
    picker = _picker(sessions)
    assert _listed(picker) == ["normal"]
    picker.press("a")
    assert _listed(picker) == ["normal", "empty", "quick", "child", "commit"]
    picker.press("a")
    assert _listed(picker) == ["normal"]


def test_a_hidden_kinds_change_is_seen_by_the_next_refresh():
    from js import settings

    store = {"SESSION_HIDDEN_KINDS": ["empty", "quick", "subagent", "script"]}
    settings.bind_live_settings(store)
    picker = _picker([
        _session("normal"),
        _session("quick", turns=1, tool_calls=1, final_len=40, started=_ts(2026, 9, 29, 6, 0)),
    ])
    assert _listed(picker) == ["normal"]
    settings.set_dotted(store, ("SESSION_HIDDEN_KINDS",), ["empty", "subagent", "script"])
    picker.press("a")
    picker.press("a")
    assert _listed(picker) == ["normal", "quick"]


def test_a_quick_limit_changed_with_the_picker_open_is_seen_by_the_next_draw():
    from js import settings

    store = {"SESSION_QUICK_TURNS_MAX": 1}
    settings.bind_live_settings(store)
    picker = _picker([_session("s", turns=2, tool_calls=0, final_len=40)])
    picker.press("a")
    assert Q.QUICK not in _body_lines(picker)[0]
    settings.set_dotted(store, ("SESSION_QUICK_TURNS_MAX",), 3)
    assert Q.QUICK in _body_lines(picker)[0]


def test_moving_the_cursor_redraws_each_row_as_a_fresh_picker_draws_it():
    sessions = [
        _session("here", started=_ts(2026, 9, 29, 9, 0)),
        _session("there", started=_ts(2026, 9, 29, 8, 0), cwd="/srv"),
        _session("here2", started=_ts(2026, 9, 29, 7, 0)),
    ]
    picker = _picker(sessions)
    _body_lines(picker)
    picker.press("down")
    picker.press("down")
    fresh = _picker(sessions)
    fresh.press("down")
    fresh.press("down")
    assert _body_lines(picker) == _body_lines(fresh)
    picker.press("up")
    picker.press("up")
    assert _body_lines(picker) == _body_lines(_picker(sessions))


def test_branches_are_nested_under_their_parent():
    picker = _picker([
        _session("parent", started=_ts(2026, 9, 17, 10, 0)),
        _session("branch", branch_of="parent", branch_point=31, started=_ts(2026, 9, 17, 11, 40)),
        _session("newer", started=_ts(2026, 9, 29, 8, 0)),
    ])
    assert [(item.session.path, item.depth) for item in picker.items] == [
        ("newer", 0), ("parent", 0), ("branch", 1)]


def test_v_cycles_flat_by_dir_by_agent_and_keeps_the_cursor_on_its_session():
    picker = _picker([_session("a", cwd=HOME), _session("b", cwd=CWD, started=_ts(2026, 9, 28, 8, 0))])
    picker.press("down")
    assert picker.current().path == "b"
    views = []
    for _ in range(3):
        picker.press("v")
        views.append(picker.view)
        assert picker.current().path == "b"
    assert views == ["dir", "agent", "flat"]
    picker.press("v")
    assert [item.group for item in picker.items if item.session is None] == ["[~]", "[~/js]"]


def test_enter_resumes_the_highlighted_session():
    picker = _picker([_session("a"), _session("b", started=_ts(2026, 9, 28, 8, 0))])
    picker.press("j")
    choice = picker.press("enter")
    assert (choice.action, choice.session.path) == (session_picker.RESUME, "b")


@pytest.mark.parametrize("key", ["escape", "q", "c-c"])
def test_esc_q_and_ctrl_c_close_with_no_choice(key):
    assert _picker([_session("a")]).press(key) is session_picker.CLOSED


def test_b_on_a_session_whose_file_is_gone_shows_an_empty_list():
    # FileNotFoundError out of the key handler killed the app.
    def gone(path):
        raise FileNotFoundError(path)

    picker = _picker([_session("a")], rows=gone)
    picker.press("b")
    assert picker.screen == "messages"
    assert picker.message_rows == []


def test_root_cwd_sessions_carry_the_here_dot():
    picker = session_picker.SessionPicker(
        [_session("a", cwd="/"), _session("b", cwd=HOME, started=_ts(2026, 9, 28, 8, 0))],
        cwd="/", home=HOME, now=NOW)
    picker.press("down")
    assert any(line.startswith("•") for line in _body_lines(picker))


@pytest.mark.parametrize("unknown", [None, ""])
def test_a_session_with_no_known_cwd_is_not_marked_here_under_root(unknown):
    # An unknown cwd must not read as "/".
    picker = session_picker.SessionPicker(
        [_session("b", cwd=HOME), _session("a", cwd=unknown, started=_ts(2026, 9, 28, 8, 0))],
        cwd="/", home=HOME, now=NOW)
    assert not any(line.startswith("•") for line in _body_lines(picker))


# --- messages and info ---------------------------------------------------------


def test_b_lists_messages_enter_branches_at_the_row_and_r_resumes_at_the_end():
    picker = _picker([_session("a")])
    picker.press("b")
    assert picker.screen == "messages"
    assert picker.message_cursor == 2
    picker.press("up")
    choice = picker.press("enter")
    assert (choice.action, choice.session.path, choice.message, choice.message_id) == (
        session_picker.BRANCH, "a", 2, "id2")
    choice = picker.press("r")
    assert (choice.action, choice.message) == (session_picker.RESUME, None)


def test_esc_from_messages_returns_to_the_list_with_both_positions_kept():
    picker = _picker([_session("a"), _session("b", started=_ts(2026, 9, 28, 8, 0))])
    picker.press("down")
    picker.press("b")
    picker.press("home")
    assert picker.press("escape") is None
    assert (picker.screen, picker.current().path) == ("list", "b")
    picker.press("b")
    assert picker.message_cursor == 0


def test_i_shows_the_path_model_stamps_token_count_and_branch_parent():
    parent = str(session_store.paths.sessions_root() / "-home-op-js" / "2026-09-17T1001-abcd" / "session.jsonl")
    picker = _picker([_session("/s/branch.jsonl", branch_of=parent, branch_point=31,
                               model_changes=(("deepseek-v4-flash", 2), ("mimo", 31)),
                               last_stamp={"model": "mimo", "provider": "xiaomi"})],
                     tokens=lambda path: 12345)
    picker.press("i")
    assert picker.screen == "info"
    values = dict(picker.info_rows())
    assert values[msgs.SESSIONS_INFO_FILE.text()] == "/s/branch.jsonl"
    assert "mimo" in values[msgs.SESSIONS_INFO_MODELS.text()]
    assert "deepseek-v4-flash" in values[msgs.SESSIONS_INFO_MODELS.text()]
    assert "12,345" in values[msgs.SESSIONS_INFO_TOKENS.text()]
    branch = values[msgs.SESSIONS_INFO_BRANCH.text()]
    assert "2026-09-17T1001-abcd" in branch and "#0031" in branch
    picker.press("escape")
    assert picker.screen == "list"


def test_tool_rows_are_labelled_by_the_models_text_or_else_the_call(tmp_path):
    path = session_store.claim(session_store.folder_for(tmp_path), "repl")
    stamp = M.stamp_for("deepseek-v4-flash", "deepseek", None)
    M.append_message(path, {"role": "user", "content": "why is it slow"})
    M.append_message(path, {"role": "assistant", "content": "sniff the fbcon timings", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": json.dumps(
            {"command": "dmesg | rg fbcon\necho done"})}}]}, stamp)
    M.append_message(path, {"role": "tool", "tool_call_id": "c1", "content": "exit=0\nSECRET OUTPUT"})
    M.append_message(path, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c2", "type": "function", "function": {"name": "shell", "arguments": json.dumps(
            {"command": "cat /proc/fb"})}}]}, stamp)
    M.append_message(path, {"role": "tool", "tool_call_id": "c2", "content": "exit=0\nMORE OUTPUT"})
    lines = Q.message_lines(session_text.rows(path))
    assert "tool:shell" in lines[1] and "sniff the fbcon timings" in lines[1]
    assert "tool:shell" in lines[2] and "$ cat /proc/fb" in lines[2]
    assert not any("OUTPUT" in line for line in lines)
    assert "deepseek-v4-flash" in lines[1] and "deepseek-v4-flash" not in lines[2]


# --- search --------------------------------------------------------------------


def test_slash_types_a_query_that_filters_live_and_shows_how_it_was_read():
    picker = _picker([_session("few", turns=2), _session("many", turns=20, started=_ts(2026, 9, 28, 8, 0))])
    picker.press("/")
    assert picker.screen == "search"
    _type(picker, ">10")
    assert _listed(picker) == ["many"]
    assert Q.describe(picker.query) in "".join(text for _, text in picker.subtitle())
    picker.press("enter")
    assert (picker.screen, _listed(picker)) == ("list", ["many"])
    picker.press("escape")
    assert (picker.query_text, _listed(picker)) == ("", ["few", "many"])
    assert picker.press("escape") is session_picker.CLOSED


def test_words_rank_by_the_search_scores_and_each_hit_shows_its_matching_line():
    seen = {}

    def search(expression):
        seen["expression"] = expression
        return {"b": -5.0, "a": -1.0}

    def lines(expression, scores):
        return [(path, Hit(score, 14, "you", None, "the niri thing", ((4, 8),))) for path, score in scores.items()]

    picker = _picker([_session("a"), _session("b", started=_ts(2026, 9, 1, 8, 0)), _session("c")],
                     search=search, lines=lines)
    picker.press("/")
    _type(picker, "niri")
    assert _listed(picker) == ["b", "a"]
    assert seen["expression"] == '"niri"*'
    picker.settle()
    body = _body_lines(picker)
    assert "#0014" in body[1] and "the niri thing" in body[1]


def _screen_text(app) -> str:
    screen = app.renderer.last_rendered_screen
    if screen is None:
        return ""
    return "\n".join("".join(row[x].char for x in sorted(row)) for _, row in sorted(screen.data_buffer.items()))


def test_matching_rows_read_after_a_key_are_drawn_without_another_key():
    gate = threading.Event()

    def lines(expression, scores):
        gate.wait(5)
        return [(path, Hit(score, 14, "you", None, "the niri thing", ((4, 8),))) for path, score in scores.items()]

    picker = _picker([_session("a")], search=lambda expression: {"a": -1.0}, lines=lines)
    picker.press("/")
    _type(picker, "niri")
    assert _listed(picker) == ["a"]
    screens: list[str] = []
    drawn: list[str] = []

    async def run() -> None:
        with create_pipe_input() as pipe:
            app = picker.application(input=pipe, output=DummyOutput())
            app.after_render += lambda _app: screens.append(_screen_text(app))
            task = asyncio.ensure_future(app.run_async())
            for _ in range(500):
                if screens:
                    break
                await asyncio.sleep(0.01)
            assert screens and "the niri thing" not in screens[-1]
            gate.set()
            for _ in range(500):
                if "the niri thing" in screens[-1]:
                    break
                await asyncio.sleep(0.01)
            drawn.extend(screens)
            app.exit()
            await task

    try:
        asyncio.run(run())
    finally:
        gate.set()
        picker.close()
    assert "the niri thing" in drawn[-1]


def _gated_search(gate: threading.Event):
    def search(expression):
        gate.wait(5)
        return {"b": -1.0}
    return search


def test_picker_closes_while_full_text_search_is_still_running():
    searching = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    reader_closed = threading.Event()
    choices = []

    def search(expression):
        searching.set()
        release.wait(5)
        return {"a": -1.0}

    class Lines:
        def __call__(self, expression, scores):
            return ()

        def close(self):
            reader_closed.set()

    picker = _picker([_session("a")], search=search, lines=Lines())
    picker.press("/")
    picker.press("n")

    def close():
        choices.append(picker.press("c-c"))
        picker.close()
        closed.set()

    closer = threading.Thread(target=close)
    try:
        assert searching.wait(2)
        closer.start()
        assert closed.wait(2)
        assert choices == [session_picker.CLOSED]
        assert not reader_closed.is_set()
    finally:
        release.set()
        if closer.ident is not None:
            closer.join(5)
        picker.close()
    assert reader_closed.wait(2)


def test_the_list_of_a_typed_search_is_drawn_when_its_scores_come_without_another_key():
    gate = threading.Event()
    picker = _picker([_session("a", agent="alpha"), _session("b", agent="beta", started=_ts(2026, 9, 1, 8, 0))],
                     search=_gated_search(gate))
    screens: list[str] = []
    drawn: list[str] = []

    async def run() -> None:
        with create_pipe_input() as pipe:
            app = picker.application(input=pipe, output=DummyOutput())
            app.after_render += lambda _app: screens.append(_screen_text(app))
            task = asyncio.ensure_future(app.run_async())
            pipe.send_text("/n")
            for _ in range(500):
                if screens and "/ n" in screens[-1]:
                    break
                await asyncio.sleep(0.01)
            drawn.append(screens[-1])
            gate.set()
            for _ in range(500):
                if "alpha" not in screens[-1]:
                    break
                await asyncio.sleep(0.01)
            drawn.append(screens[-1])
            app.exit()
            await task

    try:
        asyncio.run(run())
    finally:
        gate.set()
        picker.close()
    assert "alpha" in drawn[0] and "beta" in drawn[0]
    assert "alpha" not in drawn[1] and "beta" in drawn[1]


def test_a_key_pressed_while_a_typed_search_runs_acts_on_its_list():
    gate = threading.Event()
    picker = _picker([_session("a"), _session("b", started=_ts(2026, 9, 1, 8, 0))], search=_gated_search(gate))
    picker.press("/")
    picker.press("n")
    picker.press("enter")
    timer = threading.Timer(0.05, gate.set)
    timer.start()
    try:
        choice = picker.press("enter")
    finally:
        timer.join()
        picker.close()
    assert choice.action == session_picker.RESUME and choice.session.path == "b"


def test_a_search_that_failed_runs_again_when_typed_again():
    calls = []

    def search(expression):
        calls.append(expression)
        if len(calls) == 1:
            raise OSError("index gone")
        return {"b": -1.0}

    picker = _picker([_session("a"), _session("b")], search=search)
    picker.press("/")
    picker.press("n")
    assert _listed(picker) == []
    picker.press("backspace")
    picker.press("n")
    assert _listed(picker) == ["b"]
    picker.close()


def test_only_the_first_listed_hits_show_their_matching_row_after_a_relists_them(monkeypatch):
    monkeypatch.setattr(session_picker, "_HIT_LINES", 1)

    def lines(expression, scores):
        return [(path, Hit(score, 1, "you", None, f"gpu in {path}", ((0, 3),))) for path, score in scores.items()]

    quick = _session("quick", turns=1, tool_calls=0, final_len=10)
    picker = _picker([quick, _session("normal")], search=lambda expression: {"quick": -2.0, "normal": -1.0},
                     lines=lines)
    picker.press("/")
    _type(picker, "gpu")
    picker.settle()
    assert "gpu in normal" in "\n".join(_body_lines(picker))
    picker.press("enter")
    picker.press("a")
    picker.settle()
    body = "\n".join(_body_lines(picker))
    assert _listed(picker) == ["quick", "normal"]
    assert "gpu in quick" in body and "gpu in normal" not in body


def test_quick_sessions_are_searched_only_with_a():
    quick = _session("quick", turns=1, tool_calls=0, final_len=10)
    picker = _picker([quick, _session("normal")], search=lambda expression: {"quick": -2.0, "normal": -1.0})
    picker.press("/")
    _type(picker, "gpu")
    assert _listed(picker) == ["normal"]
    picker.press("enter")
    picker.press("a")
    assert _listed(picker) == ["quick", "normal"]


def test_backspace_and_ctrl_u_edit_the_query():
    picker = _picker([_session("a")])
    picker.press("/")
    _type(picker, "niri mb")
    picker.press("backspace")
    assert picker.query_text == "niri m"
    picker.press("c-w")
    assert picker.query_text == "niri "
    picker.press("c-u")
    assert picker.query_text == ""


def _indexed(tmp_path: Path, chats: dict[str, list[str]]) -> dict[str, str]:
    """Session files in the index, one per name, each the operator's lines
    answered with "ok"; name -> path."""
    paths = {}
    for name, said in chats.items():
        path = session_store.claim(session_store.folder_for(tmp_path / name), "repl")
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
        record_session_start(path, cwd=tmp_path / name, agent="defaultagent", model="deepseek-v4-flash", mode="repl")
        for text in said:
            M.append_message(path, {"role": "user", "content": text})
            M.append_message(path, {"role": "assistant", "content": "ok " * 300}, M.stamp_for("mimo", "xiaomi", None))
        paths[name] = str(path.resolve())
    return paths


_CHATS = {
    "niri": ["the niri compositor tears on the motherboard", "niri again"],
    "nine": ["nine gpus in one box", "rocm on the nine of them"],
    "rocm": ["build rocm for the card", "the rocm motherboard bios"],
    "none": ["nothing to see"],
}


def _settled(picker) -> tuple[list[str], list[str]]:
    picker.settle()
    return _listed(picker), _body_lines(picker)


def test_typing_extending_and_backspacing_a_query_lists_what_a_fresh_picker_lists(tmp_path):
    names_of = {path: name for name, path in _indexed(tmp_path, _CHATS).items()}
    picker = session_picker.load(tmp_path)
    picker.press("a")
    picker.press("/")
    seen = []
    try:
        for key in [*"ni", "r", "i", " ", *"mo", "backspace", "backspace", "backspace", *"ro",
                    "backspace", "backspace", "backspace", "backspace", "backspace", "backspace"]:
            picker.press(key)
            listed, body = _settled(picker)
            fresh = session_picker.load(tmp_path, query=picker.query_text)
            fresh.show_all = True
            fresh.refresh()
            try:
                assert (listed, body) == _settled(fresh)
            finally:
                fresh.close()
            seen.append((picker.query_text, {names_of[path] for path in listed}))
    finally:
        picker.close()
    names = dict(seen)
    assert names["n"] >= {"niri", "nine", "none"} and names["ni"] >= {"niri", "nine"}
    assert {"niri"} <= names["niri"] and "nine" not in names["niri"]
    assert {"niri"} <= names["niri mo"] and "rocm" not in names["niri mo"]
    assert seen[-1][0] == "" and names[""] >= set(_CHATS)


def test_a_hit_shows_the_part_of_its_matching_row_around_the_match(tmp_path):
    long_row = "filler " * 400 + "the motherboard died " + "tail " * 400
    paths = _indexed(tmp_path, {"long": [long_row]})
    picker = session_picker.load(tmp_path)
    picker.press("a")
    picker.press("/")
    try:
        _type(picker, "motherboard")
        _, body = _settled(picker)
    finally:
        picker.close()
    expression = Q.fts_expression(picker.query)
    hit = dict(session_index.matching_lines(expression, session_index.search(expression)))[paths["long"]]
    text, spans = Q.excerpt(hit.line, hit.spans)
    assert [text[a:b] for a, b in spans] == ["motherboard"]
    assert f"        {Q.hit_line(hit.number, hit.who, '')}{text}" in body


# --- how js opens it -------------------------------------------------------------


def _write_session(cwd: Path, agent: str = "defaultagent") -> Path:
    cwd.mkdir(parents=True, exist_ok=True)
    path = session_store.claim(session_store.folder_for(cwd), "repl")
    record_session_start(path, cwd=cwd, agent=agent, model="deepseek-v4-flash", mode="repl")
    M.append_message(path, {"role": "user", "content": "hello"})
    M.append_message(path, {"role": "assistant", "content": "hi"}, M.stamp_for("mimo", "xiaomi", None))
    return path


def _choice(path: Path, cwd: Path, agent: str = "defaultagent", action=session_picker.RESUME, message=None,
            message_id=None, command=()):
    session = Q.Session(path=str(path.resolve()), agent=agent, cwd=str(cwd.resolve()), command=tuple(command))
    return session_picker.Choice(action, session, message, message_id)


def _repl_cfg(tmp_path, monkeypatch):
    """make_cfg with its agent prompt in place, the working directory `tmp_path`."""
    monkeypatch.chdir(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    return cfg


def test_slash_session_opens_the_picker_and_a_chosen_session_ends_the_repl_to_switch(tmp_path, monkeypatch):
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
    first = session_text.rows(parent)[0]
    target = session_picker.session_target(_choice(parent, tmp_path / "proj", action=session_picker.BRANCH,
                                         message=first.number, message_id=first.id))
    assert target.path != parent and target.path.parent.parent == parent.parent.parent
    start = first_metadata(target.path)
    assert start["branched_from"] == {"session": session_store.link_name(parent.resolve()), "message": first.id}
    assert [m["role"] for m in M.load_replay_messages(target.path)] == ["user"]
    assert session_text.render(target.path).splitlines()[3].endswith("#0001")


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
    target = session_picker.session_target(_choice(path, tmp_path / "proj", command=["js", "-C", "proj"]))
    assert target.jailed
    ran = {}
    monkeypatch.setattr(cli.os, "execv", lambda program, argv: ran.update(argv=argv))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(Path.cwd())
    repl.exec_session(target)
    assert ran["argv"][ran["argv"].index("-C") + 1] == str((tmp_path / "proj").resolve())
    assert not session_picker.session_target(_choice(path, tmp_path / "proj", command=["js", "--commit"])).jailed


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
    monkeypatch.setattr(session_picker, "pick_session",
                        lambda cwd, query="": _choice(path, session_dir, command=["js", "-C", str(session_dir)]))
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", Path.cwd())
    monkeypatch.chdir(tmp_path)
    entered = {}

    def enter(root, **_settings):
        entered["root"] = root
        raise jail.JailError("no bwrap here")

    monkeypatch.setattr(jail, "enter", enter)
    assert cli.main(["--session"]) == 2
    assert entered["root"] == session_dir.resolve()


# --- the highlighted session's last lines ----------------------------------------


def _preview_picker(messages: list[dict], sessions=None) -> session_picker.SessionPicker:
    return _picker(sessions or [_session("a")], messages=lambda path: messages)


def _call(call_id: str) -> dict:
    return {"id": call_id, "type": "function", "function": {"name": "shell", "arguments": "{}"}}


def test_two_messages_that_open_alike_preview_the_later_one():
    picker = _preview_picker([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "Checking now\nold tail", "tool_calls": [_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "Checking now", "tool_calls": [_call("c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    ])

    body = "\n".join(_body_lines(picker))

    assert "old tail" not in body


def test_text_beside_a_tool_call_still_waiting_for_its_result_is_previewed():
    picker = _preview_picker([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "📌 old diagnosis"},
        {"role": "user", "content": "again"},
        {"role": "assistant", "content": "📌 new diagnosis", "tool_calls": [_call("c1")]},
    ])

    body = "\n".join(_body_lines(picker))

    assert "📌 new diagnosis" in body
    assert "old diagnosis" not in body


def test_a_compacted_session_previews_what_its_transcript_still_holds(tmp_path):
    """Compaction drops summarized history from the model's replay, not from
    the session; the preview reads the session. A reattached file is js's,
    not the operator's."""
    path = tmp_path / "s.jsonl"
    M.append_message(path, {"role": "user", "content": "fix the nfs mount"})
    M.append_message(path, {"role": "assistant", "content": "📌 mount fixed in fstab"})
    append_compaction_mark(path, summary="the operator fixed a mount", keep_from=2,
                             rehydrated={"role": "user", "content": "REATTACHED FILE BODY"})
    M.append_message(path, {"role": "assistant", "content": "anything else?"})
    picker = _picker([_session(str(path))], messages=_retained)

    body = "\n".join(_body_lines(picker))

    assert "fix the nfs mount" in body
    assert "📌 mount fixed in fstab" in body
    assert "REATTACHED FILE BODY" not in body


def test_a_signed_reply_kept_by_compaction_then_rolled_back_is_not_previewed(tmp_path):
    """Compaction replaces a signed reply with a copy without its signature;
    the rollback that takes the copy out takes the reply out."""
    path = tmp_path / "s.jsonl"
    M.append_message(path, {"role": "user", "content": "why is it slow"})
    M.append_message(path, {"role": "assistant", "content": "📌 old diagnosis",
                            "reasoning_parts": [{"type": "thinking", "signature": "sig"}],
                            "reasoning_from": {"provider": "anthropic", "model": "m"}})
    append_compaction_mark(path, summary="asked why it is slow", keep_from=0)
    M.append_mark(path, "rollback_to:2")
    M.append_message(path, {"role": "assistant", "content": "current reply"})
    picker = _picker([_session(str(path))], messages=_retained)

    body = "\n".join(_body_lines(picker))

    assert "current reply" in body
    assert "old diagnosis" not in body


def test_a_session_from_before_the_record_envelope_is_previewed(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "old question"}) + "\n"
                    + json.dumps({"role": "assistant", "content": "📌 old answer"}) + "\n", encoding="utf-8")
    picker = _picker([_session(str(path))], messages=_retained)

    body = "\n".join(_body_lines(picker))

    assert "old question" in body
    assert "📌 old answer" in body


def test_an_open_picker_previews_a_session_file_that_changed(tmp_path):
    path = tmp_path / "s.jsonl"
    M.append_message(path, {"role": "user", "content": "first"})
    picker = _picker([_session(str(path))], messages=_retained)
    _body_lines(picker)
    M.append_message(path, {"role": "user", "content": "second"})

    assert "second" in "\n".join(_body_lines(picker))


def test_session_picker_accepts_its_view_and_streams(monkeypatch):
    from types import SimpleNamespace

    from js import picker

    source, target = object(), object()
    seen = []
    state = SimpleNamespace(application=lambda **kwargs: seen.append(kwargs) or "app", close=lambda: None)
    monkeypatch.setattr(picker, "run_modal", lambda app: app)
    assert session_picker.pick_session("/work", input=source, output=target,
                                       load_picker=lambda *args: state) == "app"
    assert seen == [{"input": source, "output": target}]
