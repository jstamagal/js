"""Sessions filed by start directory, the .txt beside each record, the stamp
on every assistant message, start metadata, branches, titles, and --session
lookup across folders. Every test runs in the tmp HOME the conftest installs."""

from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path

import pytest
from repl_driver import stub_screen, turn_stub
from session_marks import append_compaction_mark
from turn_driver import reply

from js import (
    cli,
    context_window,
    memory as M,
    model_metadata,
    run_assembly,
    runtime,
    session_catalog,
    session_store,
    supervisor,
    swarm_run,
    usage,
)
from js.config import from_env
from js.memory import load_replay_messages
from js.model_client import ModelStreamResult
from js.session_catalog import (
    append_title,
    branch_session,
    first_metadata,
    last_stamp,
    record_session_start,
    session_title,
)
from js.toolkit import ToolContext, subagents
from js.toolkit.subagents import task


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(model_metadata, "accepts_image_input", lambda *a, **k: False)
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)
    for name in ("JS_DEFAULT_AGENT", "JS_SESSION", "JS_MODEL"):
        monkeypatch.delenv(name, raising=False)


def _replies(monkeypatch, *results: ModelStreamResult) -> None:
    queue = list(results)

    def stream(**_kwargs):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)


def _all_sessions() -> list[Path]:
    root = session_store.paths.sessions_root()
    return sorted(root.rglob(session_store.SESSION_FILE)) if root.is_dir() else []


def _dir(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- layout ------------------------------------------------------------------


def test_the_folder_is_the_start_path_with_slashes_and_underscores_as_dashes():
    assert session_store.slug("/home/some_user/js") == "-home-some-user-js"
    assert session_store.slug("/") == "-"


def test_a_new_session_lands_in_its_start_directory_folder_under_a_dated_name(monkeypatch, tmp_path):
    work = _dir(tmp_path, "my_project")
    monkeypatch.chdir(work)
    _replies(monkeypatch, reply(text="OK"))

    assert cli.main(["-p", "hello"]) == 0

    [session] = _all_sessions()
    assert session.parent.parent == session_store.paths.sessions_root() / session_store.slug(work)
    assert session_store.chat_kind(session.parent.name) == "prompt"
    assert session_store.text_path(session).is_file()


# --- the .txt transcript -----------------------------------------------------


def test_the_txt_follows_the_record_as_the_session_goes_on(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _replies(monkeypatch, reply(text="first answer"))
    assert cli.main(["--session", "ongoing", "-p", "first question"]) == 0
    _replies(monkeypatch, reply(text="second answer"))

    assert cli.main(["--session", "ongoing", "-p", "second question"]) == 0

    [session] = _all_sessions()
    txt = session_store.text_path(session).read_text(encoding="utf-8")
    for number, said in enumerate(("first question", "first answer", "second question", "second answer"), 1):
        [row] = [line for line in txt.splitlines() if said in line]
        assert session_store.point_label(number) in row


def test_the_txt_drops_rows_a_rollback_took_back_and_names_each_model_change(tmp_path):
    session = tmp_path / "s" / "session.jsonl"
    question = {"role": "user", "content": "question"}
    M.append_message(session, question)
    M.append_message(session, {"role": "assistant", "content": "withdrawn"}, stamp=M.stamp_for("m1", "p", None))
    M.persist_messages(session, [question])
    M.append_message(session, {"role": "assistant", "content": "kept"}, stamp=M.stamp_for("m1", "p", None))
    M.append_message(session, {"role": "user", "content": "again"})
    M.append_message(session, {"role": "assistant", "content": "other"}, stamp=M.stamp_for("m2", "p", None))

    lines = session_store.text_path(session).read_text(encoding="utf-8").splitlines()

    # A row keeps its message's number in the record.
    for number, said in ((1, "question"), (3, "kept"), (4, "again"), (5, "other")):
        [row] = [line for line in lines if said in line]
        assert session_store.point_label(number) in row
    assert "withdrawn" not in "\n".join(lines)
    assert any("m1" in line and "m2" in line and session_store.point_label(5) in line for line in lines)


# --- subagent runs -------------------------------------------------------------


def test_a_subagent_run_is_filed_under_its_parent_session(monkeypatch, tmp_path):
    work = _dir(tmp_path, "work")
    monkeypatch.chdir(work)
    parent = from_env()
    context = ToolContext(cwd=work)
    context.config = parent
    _replies(monkeypatch, reply(text="child done"))

    assert "child done" in task(["do the thing"], agent_id="do", context=context)

    chat = session_store.chat_of(parent.session_file)
    children = sorted((chat / session_store.paths.AGENTS_DIR).glob("*/session.jsonl"))
    assert len(children) == 1
    assert children[0].parent == session_store.paths.subagent_dir(chat, "subagents/do", 1)
    assert session_store.text_path(children[0]).is_file()
    metadata = first_metadata(children[0])
    assert metadata["mode"] == "subagent"
    assert metadata["parent_session"] == session_store.link_name(parent.session_file)
    assert session_store.linked_file(metadata["parent_session"]) == parent.session_file
    assert [p.parent for p in parent.sessions_dir.glob("*/session.jsonl")] == [parent.session_file.parent]


# --- stamps and resume -----------------------------------------------------------


def _repl(monkeypatch, argv, lines, models):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, lines, wait=True)

    def turn(cfg, system, messages, *a, **k):
        models.append(cfg.model)
        messages.append({"role": "assistant", "content": f"on {cfg.model}"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(turn))
    assert cli.main([*argv]) == 0


def test_a_session_resumes_on_the_model_it_was_switched_to(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    models: list[str] = []
    _repl(monkeypatch, ["--model", "model-x"], ["hello", "/model model-y", "switched"], models)
    [session] = _all_sessions()
    assert models == ["model-x", "model-y"]

    _repl(monkeypatch, ["--session", session.parent.name], ["resumed"], models)

    assert models[-1] == "model-y"
    stamps = [json.loads(line).get("stamp") for line in session.read_text(encoding="utf-8").splitlines()
              if json.loads(line).get("kind") == "message" and json.loads(line)["message"]["role"] == "assistant"]
    assert [stamp["model"] for stamp in stamps] == ["model-x", "model-y", "model-y"]
    assert last_stamp(session)["model"] == "model-y"


def test_the_async_repl_stamps_each_answer_with_the_model_it_ran_on(monkeypatch, tmp_path):
    from repl_driver import run_async

    monkeypatch.chdir(_dir(tmp_path, "work"))

    first_turn_started = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        first_turn_started.set()
        messages.append({"role": "assistant", "content": f"on {cfg.model}"})

    async def script(on_line):
        await on_line("first")
        # A queued line takes the live model when its turn starts, so /model
        # waits until the first turn has started and ended.
        await first_turn_started.wait()
        for job in supervisor.get_current().jobs("turn"):
            await job.task
        await on_line("/model model-y")
        await on_line("second")

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    cfg = from_env()

    run_async(monkeypatch, cfg, script, model="model-x")

    records = [json.loads(line) for line in cfg.session_file.read_text(encoding="utf-8").splitlines()]
    stamps = [record["stamp"]["model"] for record in records
              if record.get("kind") == "message" and record["message"]["role"] == "assistant"]
    assert stamps == ["model-x", "model-y"]
    assert last_stamp(cfg.session_file)["model"] == "model-y"


def test_a_prompt_run_resumes_on_the_last_stamp_too(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    seen: list[str] = []

    def stream(**kwargs):
        seen.append(kwargs.get("model_id"))
        return reply(text="OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert cli.main(["--session", "carry", "--model", "model-y", "-p", "one"]) == 0

    assert cli.main(["--session", "carry", "-p", "two"]) == 0

    assert seen == ["model-y", "model-y"]


def test_a_prompt_run_records_its_model_flag_in_the_start_record(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))

    def stream(**_kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    assert cli.main(["--session", "flagged", "--model", "model-y", "-p", "one"]) == 1

    [session] = _all_sessions()
    # The turn wrote no stamp, so the start is what a resume comes back on.
    assert first_metadata(session)["model"] == "model-y"
    assert last_stamp(session)["model"] == "model-y"


def test_a_start_record_keeps_the_provider_a_resume_comes_back_on(monkeypatch, tmp_path):
    from js import logins

    monkeypatch.chdir(_dir(tmp_path, "work"))
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    calls: list[dict] = []

    def stream(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("provider down")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    assert cli.main(["--session", "died", "--model", "deepseek/deepseek-v4-pro", "-p", "one"]) == 1
    [session] = _all_sessions()
    assert first_metadata(session)["model"] == "deepseek-v4-pro"
    assert first_metadata(session)["provider"] == "deepseek"

    assert cli.main(["--session", "died", "-p", "two"]) == 1
    assert (calls[-1]["provider_id"], calls[-1]["model_id"]) == ("deepseek", "deepseek-v4-pro")


@pytest.mark.parametrize("name", ["prompt-2026-09-29-08-02", "task-2026-09-29-08-02-3"])
def test_a_generated_session_name_that_matches_nothing_is_an_error(monkeypatch, tmp_path, name):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _replies(monkeypatch, reply(text="OK"))

    assert cli.main(["--session", name, "-p", "hi"]) == 2
    assert _all_sessions() == []


def test_the_status_bar_shows_the_running_model_and_follows_model(monkeypatch, tmp_path):
    from repl_driver import run_async

    monkeypatch.chdir(_dir(tmp_path, "work"))
    built: dict = {}
    bars: list[str] = []

    async def turn(cfg, system, messages, telemetry, **kwargs):
        messages.append({"role": "assistant", "content": f"on {cfg.model}"})

    async def script(on_line):
        bars.append(built["status"](200))
        await on_line("/model model-y")
        bars.append(built["status"](200))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    cfg = from_env()
    configured = cfg.model
    assert configured not in ("model-x", "model-y")

    run_async(monkeypatch, cfg, script, model="model-x", screen_parts=built)

    assert "model-x" in bars[0] and configured not in bars[0]
    assert "model-y" in bars[1] and "model-x" not in bars[1]


def test_a_no_save_repl_writes_no_session_and_lists_none(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    models: list[str] = []

    _repl(monkeypatch, ["-n"], ["hello", "/model model-y", "/name nothing"], models)

    assert models  # the turn ran
    assert _all_sessions() == []
    capsys.readouterr()
    assert cli.main(["--list-sessions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_a_no_save_repl_on_a_named_session_reads_it_and_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _repl(monkeypatch, ["--session", "kept"], ["hello"], [])
    [session] = _all_sessions()
    before = session.read_bytes()
    history = [m["content"] for m in load_replay_messages(session)]
    seen: list[list[str]] = []

    def turn(cfg, system, messages, *a, **k):
        seen.append([m["content"] for m in messages])
        messages.append({"role": "assistant", "content": "again"})

    stub_screen(monkeypatch, ["more", "/model model-y"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(turn))
    assert cli.main(["-n", "--session", "kept"]) == 0

    assert seen == [[*history, "more"]]
    assert session.read_bytes() == before


def test_model_is_remembered_by_resume_before_any_turn_runs_on_it(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    models: list[str] = []
    _repl(monkeypatch, ["--model", "model-x"], ["hello"], models)
    [session] = _all_sessions()

    _repl(monkeypatch, ["--session", session.parent.name], ["/model model-y"], models)
    _repl(monkeypatch, ["--session", session.parent.name], ["resumed"], models)

    assert models == ["model-x", "model-y"]
    [switch] = [record for record in _lines(session) if record.get("kind") == "model_switch"]
    # The record names the model switched from as well, for a note about the switch.
    assert switch["previous"]["model"] == "model-x"
    assert switch["stamp"]["model"] == "model-y"


def test_the_stamped_provider_rides_only_where_routing_takes_it():
    from types import SimpleNamespace

    on_deepseek = SimpleNamespace(model="deepseek-v4-flash", provider_id="deepseek")

    assert run_assembly.stamp_model({"model": "deepseek-v4-flash", "provider": "deepseek"}, on_deepseek) is None
    assert run_assembly.stamp_model({"model": "deepseek-v4-pro", "provider": "deepseek"}, on_deepseek) == \
        "deepseek/deepseek-v4-pro"
    # A stamped provider that is not the configured one and has no login
    # falls back to the configured model.
    assert run_assembly.stamp_model({"model": "a/b", "provider": "no-such-provider"}, on_deepseek) is None
    assert run_assembly.stamp_model({"model": "gpt-x", "provider": "openai"}, on_deepseek) is None
    assert run_assembly.stamp_model({"model": "m"}, SimpleNamespace(model="m", provider_id=None)) is None


# --- start metadata ----------------------------------------------------------------


def test_each_start_records_its_mode_and_command_line(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _replies(monkeypatch, reply(text="OK"))

    assert cli.main(["--session", "oneshot", "-p", "hi"]) == 0
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"piped words")))
    assert cli.main(["--session", "piped"]) == 0
    _repl(monkeypatch, ["--session", "chat"], ["hello"], [])

    folder = session_store.folder_for(Path.cwd())
    assert first_metadata(folder / "oneshot" / "session.jsonl")["mode"] == "-p"
    assert first_metadata(folder / "oneshot" / "session.jsonl")["command"] == ["js", "--session", "oneshot", "-p", "hi"]
    assert first_metadata(folder / "piped" / "session.jsonl")["mode"] == "pipe"
    assert first_metadata(folder / "chat" / "session.jsonl")["mode"] == "repl"


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_branch_records_its_parent_and_the_id_of_the_message_it_split_at(tmp_path):
    parent = session_store.claim(session_store.folder_for(tmp_path), "repl")
    record_session_start(parent, cwd=tmp_path, agent="defaultagent", mode="repl")
    for index, role in enumerate(("user", "assistant", "user", "assistant"), 1):
        M.append_message(parent, {"role": role, "content": f"m{index}"}, stamp=M.stamp_for("m", "p", None))
    messages = [record for record in _lines(parent) if record["kind"] == "message"]
    split = messages[1]["id"]

    branch = branch_session(parent, split, cwd=tmp_path, agent="defaultagent", mode="repl")

    assert branch.parent.parent == parent.parent.parent and branch != parent
    assert [m["content"] for m in load_replay_messages(branch)] == ["m1", "m2"]
    metadata = first_metadata(branch)
    assert metadata["branched_from"] == {"session": session_store.link_name(parent), "message": split}
    copied = [record for record in _lines(branch) if record["kind"] == "message"]
    assert [(r["id"], r["parent"]) for r in copied] == [(r["id"], r["parent"]) for r in messages[:2]]
    assert metadata["parent"] == split
    lines = session_store.text_path(branch).read_text(encoding="utf-8").splitlines()
    assert any(parent.parent.name in line and session_store.point_label(2) in line for line in lines)


def test_a_branch_at_an_id_the_parent_lacks_is_refused(tmp_path):
    parent = session_store.claim(session_store.folder_for(tmp_path), "repl")
    M.append_message(parent, {"role": "user", "content": "m1"})

    with pytest.raises(ValueError):
        branch_session(parent, "00000000", cwd=tmp_path)
    assert list(parent.parent.parent.glob("*/session.jsonl")) == [parent]


# --- record ids ------------------------------------------------------------------


def test_every_record_gets_a_unique_id_and_the_parent_on_its_path(tmp_path):
    session = session_store.claim(session_store.folder_for(tmp_path), "repl")
    record_session_start(session, cwd=tmp_path, agent="defaultagent")
    M.append_system_prompt(session, "sys")
    M.append_message(session, {"role": "user", "content": "one"})
    M.persist_messages(session, [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}],
                       stamp=M.stamp_for("m", "p", None))
    append_title(session, "a title")
    M.persist_messages(session, [{"role": "user", "content": "one"}, {"role": "assistant", "content": "other"}])

    records = _lines(session)
    ids = [record["id"] for record in records]
    assert all(re.fullmatch(r"[0-9a-f]{8}", record_id) for record_id in ids)
    assert len(set(ids)) == len(ids)
    path = [record for record in records if record["kind"] in ("message", "mark")]
    assert path[0]["parent"] is None
    assert [record["parent"] for record in path[1:]] == [record["id"] for record in path[:-1]]
    assert any(record.get("marker", "").startswith("rollback_to:") for record in path)
    # A start or title record hangs off the path record before it.
    for index, record in enumerate(records):
        if record["kind"] in ("session_metadata", "title"):
            before = [r["id"] for r in records[:index] if r["kind"] in ("message", "mark")]
            assert record["parent"] == (before[-1] if before else None)


def test_an_id_the_file_already_holds_is_drawn_again(tmp_path, monkeypatch):
    session = session_store.claim(session_store.folder_for(tmp_path), "repl")
    M.append_message(session, {"role": "user", "content": "one"})
    taken = _lines(session)[0]["id"]
    draws = iter([taken, taken, "bbbbbbbb"])
    monkeypatch.setattr(session_store, "secrets", type("S", (), {"token_hex": staticmethod(lambda _n: next(draws))}))

    session_store.append(session, {"kind": "mark", "version": 1, "ts": 1.0, "marker": "x"})

    assert [(r["id"], r["parent"]) for r in _lines(session)][1] == ("bbbbbbbb", taken)


def test_ids_chain_across_writers_to_the_same_file(tmp_path):
    session = session_store.claim(session_store.folder_for(tmp_path), "repl")
    M.append_message(session, {"role": "user", "content": "one"})
    # Another process appends behind this one's back.
    with session.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"id": "0123abcd", "parent": _lines(session)[-1]["id"], "kind": "message",
                                 "version": 1, "ts": 1.0, "message": {"role": "assistant", "content": "two"}}) + "\n")

    M.append_message(session, {"role": "user", "content": "three"})

    assert _lines(session)[-1]["parent"] == "0123abcd"


def test_a_torn_last_line_does_not_swallow_the_next_record(tmp_path):
    session = session_store.claim(session_store.folder_for(tmp_path), "repl")
    M.append_message(session, {"role": "user", "content": "one"})
    with session.open("a", encoding="utf-8") as stream:
        stream.write('{"id":"deadbeef","kind":"mess')

    M.append_message(session, {"role": "user", "content": "two"})

    assert [m["content"] for m in load_replay_messages(session)] == ["one", "two"]


def test_replay_ignores_ids_and_parents(tmp_path):
    session = session_store.claim(session_store.folder_for(tmp_path), "repl")
    live = [{"role": "user", "content": "one"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}]},
            {"role": "user", "content": "interrupted"}]
    M.persist_messages(session, live)
    M.persist_messages(session, [*live[:2], {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                                 {"role": "assistant", "content": "done"}])
    append_compaction_mark(session, summary="so far", keep_from=2)
    M.append_message(session, {"role": "user", "content": "after"})
    bare = session.with_name("bare.jsonl")
    bare.write_text("".join(json.dumps({k: v for k, v in record.items() if k not in ("id", "parent")}) + "\n"
                            for record in _lines(session)), encoding="utf-8")

    assert "id" not in _lines(bare)[0]
    assert M.load_replay_messages(session) == M.load_replay_messages(bare)
    assert M.load_replay_messages(session)[0]["content"].startswith("<compaction-summary>")


def test_name_pins_a_title_on_the_session(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _repl(monkeypatch, ["--session", "titled"], ["/name fbcon lag", "hello"], [])
    capsys.readouterr()

    session = session_store.folder_for(Path.cwd()) / "titled" / "session.jsonl"
    assert session_title(session) == "fbcon lag"
    assert cli.main(["--list-sessions", "--json"]) == 0
    [record] = json.loads(capsys.readouterr().out)
    assert record["title"] == "fbcon lag"


def test_sessions_rename_titles_only_the_chat_it_names(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _repl(monkeypatch, ["--session", "kept"], ["hello"], [])
    before = _all_sessions()

    assert cli.main(["sessions", "rename", "kept", "fbcon", "lag"]) == 0
    assert cli.main(["sessions", "rename", "missing", "fbcon"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["sessions", "rename", "kept", " "])

    assert _all_sessions() == before
    assert session_title(session_store.folder_for(Path.cwd()) / "kept" / "session.jsonl") == "fbcon lag"


# --- --session lookup ------------------------------------------------------------------


def test_session_name_resumes_from_any_directory(monkeypatch, tmp_path):
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.chdir(_dir(tmp_path, "a"))
    assert cli.main(["--session", "shared", "-p", "one"]) == 0
    monkeypatch.chdir(_dir(tmp_path, "b"))

    assert cli.main(["--session", "shared", "-p", "two"]) == 0

    [session] = _all_sessions()
    assert session.parent == session_store.folder_for(tmp_path / "a") / "shared"
    assert [m["content"] for m in load_replay_messages(session)] == ["one", "OK", "two", "OK"]


def test_a_name_in_two_other_folders_is_refused_with_both_paths(monkeypatch, tmp_path, capsys):
    found = []
    for name in ("a", "b"):
        path = session_store.folder_for(_dir(tmp_path, name)) / "dup" / "session.jsonl"
        M.append_message(path, {"role": "user", "content": name})
        M.append_message(path, {"role": "assistant", "content": "OK"})
        found.append(path)
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.chdir(_dir(tmp_path, "c"))

    assert cli.main(["--session", "dup", "-p", "which"]) == 2

    err = capsys.readouterr().err
    assert str(found[0]) in err and str(found[1]) in err
    assert _all_sessions() == sorted(found)
    # The current directory's folder comes first, so there it is not ambiguous.
    monkeypatch.chdir(tmp_path / "a")
    assert cli.main(["--session", "dup", "-p", "mine"]) == 0
    assert [m["content"] for m in load_replay_messages(found[0])][-2:] == ["mine", "OK"]


def test_a_generated_name_resumes_from_another_directory(monkeypatch, tmp_path):
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.chdir(_dir(tmp_path, "a"))
    assert cli.main(["-p", "one"]) == 0
    [session] = _all_sessions()
    monkeypatch.chdir(_dir(tmp_path, "b"))

    assert cli.main(["--session", session.parent.name, "-p", "two"]) == 0

    assert _all_sessions() == [session]
    assert [m["content"] for m in load_replay_messages(session)] == ["one", "OK", "two", "OK"]


def test_a_bare_session_flag_is_the_pickers_and_starts_nothing(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))

    assert cli.main(["--session"]) == 2

    assert _all_sessions() == []


def test_last_finds_the_latest_session_from_another_directory(monkeypatch, tmp_path):
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.setattr(session_catalog, "run_from_a_shell", lambda: True)
    monkeypatch.chdir(_dir(tmp_path, "a"))
    assert cli.main(["-p", "one"]) == 0
    monkeypatch.chdir(_dir(tmp_path, "b"))

    assert cli.main(["--last", "-p", "two"]) == 0

    [session] = _all_sessions()
    assert [m["content"] for m in load_replay_messages(session)] == ["one", "OK", "two", "OK"]


def test_last_passes_over_the_chats_of_subagents_and_swarm_agents(monkeypatch, tmp_path):
    """They run the same agent, and --last went on in theirs."""
    monkeypatch.setattr(session_catalog, "run_from_a_shell", lambda: True)
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.chdir(_dir(tmp_path, "a"))
    assert cli.main(["-p", "one"]) == 0
    [mine] = _all_sessions()
    cfg = from_env(session=str(mine))
    swarm = session_store.chat_of(session_store.claim(session_store.folder_for(Path.cwd()), "swarm"))
    for theirs in (subagents._child_cfg(cfg, mine, cfg.agent_id, None),
                   swarm_run._agent_config(swarm_run.AgentSpec(name="one", opener="hi"), swarm_chat=swarm)):
        assert theirs.agent_id == cfg.agent_id
        M.append_message(theirs.session_file, {"role": "user", "content": "theirs"})

    assert cli.main(["--last", "-p", "two"]) == 0

    assert [m["content"] for m in load_replay_messages(mine)] == ["one", "OK", "two", "OK"]


def test_lp_resumes_the_last_session_on_its_model_route_and_effort(monkeypatch, tmp_path):
    seen: list[dict] = []

    def stream(**kwargs):
        seen.append(kwargs)
        return reply(text="OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    monkeypatch.setattr(session_catalog, "run_from_a_shell", lambda: True)
    monkeypatch.chdir(_dir(tmp_path, "a"))
    assert cli.main(["-m", "first-model", "-r", "high", "-p", "one"]) == 0

    assert cli.main(["-lp", "two"]) == 0

    [session] = _all_sessions()
    assert [m["content"] for m in load_replay_messages(session)] == ["one", "OK", "two", "OK"]
    keys = ("model_id", "provider_id", "provider_base_url", "reasoning_effort")
    assert [seen[1][k] for k in keys] == [seen[0][k] for k in keys]
    assert seen[1]["model_id"] == "first-model" and seen[1]["reasoning_effort"] == "high"


def test_lp_with_p_is_refused(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "a"))

    with pytest.raises(SystemExit) as exc:
        cli.main(["-lp", "two", "-p", "three"])

    assert exc.value.code == 2


@pytest.mark.parametrize("newer", ["a script's", "an agent's", "empty", "a script's in the typed chat",
                                   "messages written again"])
def test_last_opens_the_chat_a_person_typed_in_last(monkeypatch, tmp_path, newer):
    """Whatever js wrote since, and to whichever chat."""
    monkeypatch.chdir(tmp_path)
    folder = session_store.folder_for(tmp_path)
    typed, older = session_store.session_file_of(folder / "typed"), session_store.session_file_of(folder / "older")
    said = {"role": "user", "content": "hi"}
    for chat in (older, typed):
        record_session_start(chat, cwd=tmp_path, agent="one", mode="repl", by_hand=True)
        M.append_message(chat, {"role": "assistant", "content": "hello"})
        M.append_message(chat, said)
    record_session_start(older, cwd=tmp_path, agent="one", mode="-p", by_hand=False)
    M.append_message(older, said)
    if newer == "a script's in the typed chat":
        record_session_start(typed, cwd=tmp_path, agent="one", mode="-p", by_hand=False)
        M.append_message(typed, said)
    elif newer == "messages written again":
        for chat, by_hand in ((older, True), (typed, False)):
            record_session_start(chat, cwd=tmp_path, agent="one", mode="repl", by_hand=by_hand)
            live = M.load_replay_messages(chat)
            live[0] = {**live[0], "content": "cleared"}
            M.persist_messages(chat, live)
    else:
        other = session_store.session_file_of(folder / "other")
        record_session_start(other, cwd=tmp_path, agent="two", mode="-p" if newer == "a script's" else "repl",
                             by_hand=newer != "a script's")
        if newer == "an agent's":
            other = session_store.session_file_of(folder / "other" / "agents" / "two-01")
            record_session_start(other, cwd=tmp_path, agent="two", mode="subagent")
        if newer != "empty":
            M.append_message(other, said)

    assert session_catalog.last_typed() == typed
    assert session_catalog.last_typed("one") == typed
    assert session_catalog.last_typed("two") is None


def test_a_run_a_js_tool_started_is_not_by_hand(monkeypatch, tmp_path):
    monkeypatch.setattr(session_catalog, "run_from_a_shell", lambda: True)
    monkeypatch.setenv("JS_WORK", str(tmp_path))
    _replies(monkeypatch, reply(text="OK"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["-p", "one"]) == 0
    assert session_catalog.last_typed() is None


def test_a_branch_starts_its_usage_totals_at_zero(tmp_path):
    parent = session_store.claim(session_store.folder_for(tmp_path), "repl")
    record_session_start(parent, cwd=tmp_path, agent="defaultagent", mode="repl")
    M.append_message(parent, {"role": "user", "content": "m1"})
    usage.charge(parent, usage.CallUsage(model="m", provider=None, input_tokens=50))
    M.append_message(parent, {"role": "assistant", "content": "m2"})
    split = [record for record in _lines(parent) if record["kind"] == "message"][1]["id"]

    branch = branch_session(parent, split, cwd=tmp_path, agent="defaultagent", mode="repl")

    assert usage.load(parent).input_tokens == 50
    assert usage.load(branch).calls == 0
    assert [m["content"] for m in load_replay_messages(branch)] == ["m1", "m2"]


# --- chat names ------------------------------------------------------------------


def test_two_processes_claiming_in_one_minute_get_the_name_and_its_second(tmp_path):
    import subprocess
    import sys

    folder = tmp_path / "sessions" / "-proj"
    code = ("import sys; from pathlib import Path; from js import session_store; "
            "print(session_store.claim(Path(sys.argv[1]), 'prompt', now=float(sys.argv[2])))")
    now = "1790000000"
    runs = [subprocess.Popen([sys.executable, "-c", code, str(folder), now], stdout=subprocess.PIPE, text=True)
            for _ in range(2)]
    claimed = sorted(Path(run.communicate()[0].strip()).parent.name for run in runs)

    started = session_store.datetime.fromtimestamp(float(now))
    assert claimed == sorted(session_store.paths.chat_name("prompt", started, number) for number in (1, 2))


def test_a_given_name_is_the_directory_name_as_given_and_resumes(monkeypatch, tmp_path):
    monkeypatch.chdir(_dir(tmp_path, "work"))
    _replies(monkeypatch, reply(text="OK"))

    assert cli.main(["--session", "troop-1-kivu.v2", "-p", "one"]) == 0
    assert cli.main(["--session", "troop-1-kivu.v2", "-p", "two"]) == 0

    [session] = _all_sessions()
    assert session.parent == session_store.folder_for(Path.cwd()) / "troop-1-kivu.v2"
    assert [m["content"] for m in load_replay_messages(session)] == ["one", "OK", "two", "OK"]
