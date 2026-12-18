import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import ai
import ai.types.usage
import pytest
from repl_driver import run_async
from turn_driver import js

from js import (
    cli,
    loop_controller,
    memory,
    persona,
    promptexpand,
    runtime,
    screen,
    session_store,
    supervisor,
)
from js.config import from_env
from js.model_client import ModelStreamResult
from js.session_catalog import last_stamp
from js.toolkit import ToolContext
from js.toolkit.subagents import task


def _agent(tmp_path, monkeypatch, files):
    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JS_DEFAULT_AGENT", "voice")
    monkeypatch.setenv("JS_MODEL", "offline-test-model")
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))
    directory = tmp_path / ".js" / "etc" / "agents" / "voice"
    directory.mkdir(parents=True)
    (directory / "00-prompt.md").write_text("SYSTEM", encoding="utf-8")
    for name, content in files.items():
        (directory / name).write_bytes(content.encode("utf-8"))
    return directory


def _model(monkeypatch, answers):
    answers = iter(answers)
    requests = []

    def stream(**kwargs):
        requests.append([
            (message.role, "".join(part.text for part in message.parts if part.kind == "text"))
            for message in kwargs["messages"]
        ])
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        kwargs["on_text"](answer)
        return ModelStreamResult(
            text=answer, tool_calls=[], reasoning="",
            usage=ai.types.usage.Usage(input_tokens=0, output_tokens=1),
            finish_reason="stop", assistant_message=ai.assistant_message(answer),
        )

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    return requests


def _saved(tmp_path):
    return session_store.folder_for(tmp_path) / "seeded" / "session.jsonl"


def test_only_keyword_files_load_and_other_markdown_is_not_read(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {
        "1-user.md": "USER",
        "1-agent.md": "ASSISTANT",
        "2-benchmark.md": "BENCHMARK",
        "02-env.md": "ENV",
        "README.md": "README",
        "CHANGELOG.md": "CHANGELOG",
        "03-notes.md": "NOTES",
    })
    source = tmp_path / "troop.md"
    source.write_text("TROOP", encoding="utf-8")
    (directory / "01-prompt.md").symlink_to(source)
    spec = persona.load_prompt_spec(directory)
    assert spec.system == "SYSTEM\n\nTROOP\n\nENV\n"


def test_cli_selects_parent_and_child_prompts_independently(tmp_path, monkeypatch):
    parent = _agent(tmp_path, monkeypatch, {})
    child = parent / "workflow-creator"
    child.mkdir()
    (child / "01-prompt.md").write_text("CHILD %%CURRENT_SESSION_AGENT%%")
    requests = _model(monkeypatch, ["first", "second"])

    for agent in ("voice", "voice/workflow-creator"):
        assert js(monkeypatch, "-a", agent, "--no-save", "-p", "hello") == 0
    assert [request[0] for request in requests] == [
        ("system", "SYSTEM\n"), ("system", "CHILD voice/workflow-creator\n"),
    ]


def test_env_files_can_be_left_out_and_prompt_files_replaced(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {"01-prompt.md": "MORE", "02-env.md": "ENV"})
    assert persona.load_prompt_spec(directory, env=False).system == "SYSTEM\n\nMORE\n"
    assert persona.load_prompt_spec(directory, prompt="OTHER").system == "OTHER\n\nENV\n"


def test_pairs_seed_exact_contents_and_agent_only_files_seed_assistant(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "  user\r\n\r\n",
        "01-agent.md": "---\nexample: literal\n---\n  assistant\n\n",
        "02-agent.md": "arr matey\n",
    })
    requests = _model(monkeypatch, ["done"])
    assert js(monkeypatch, "--session", "seeded", "-p", "now") == 0
    assert len(requests) == 1
    assert requests[0][1:4] == [
        ("user", "  user\r\n\r\n"),
        ("assistant", "---\nexample: literal\n---\n  assistant\n\n"),
        ("assistant", "arr matey\n"),
    ]
    saved = memory.load_replay_messages(_saved(tmp_path))
    assert [(message["role"], message["content"]) for message in saved[:3]] == requests[0][1:4]


def test_user_files_run_numerically_and_expand_after_previous_reply_is_saved(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "1-user.md": "I want you to talk like a pirate",
        "2-user.md": "!{sh grep -qw 'arr' '%%CURRENT_SESSION_FULLPATH%%' && printf ahoy || printf 'are ye not a pirate matey'}",
        "10-user.md": "third",
    })
    requests = _model(monkeypatch, ["arr matey", "aye", "third reply", "done"])
    assert js(monkeypatch, "--session", "seeded", "-p", "now") == 0
    assert [request[-1] for request in requests] == [
        ("user", "I want you to talk like a pirate"),
        ("user", "ahoy"),
        ("user", "third"),
        ("user", "now"),
    ]
    assert [message["content"] for message in memory.load_replay_messages(_saved(tmp_path))] == [
        "I want you to talk like a pirate", "arr matey", "ahoy", "aye", "third", "third reply", "now", "done",
    ]


def test_a_user_file_naming_prompt_takes_the_prompt_and_it_is_not_sent_again(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "seed: %%PROMPT%%\nshape it",
        "02-user.md": "!{sh python3 extract.py '%%CURRENT_SESSION_FULLPATH%%'}\n%%PASS%%",
    })
    extracted = tmp_path / "extracted"
    (tmp_path / "extract.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "assert 'gorilla body' in Path(sys.argv[1]).read_text()\n"
        "Path('extracted').touch()\n",
        encoding="utf-8",
    )
    requests = _model(monkeypatch, ["gorilla body"])
    assert js(monkeypatch, "--session", "seeded", "-p", "fig mud tick") == 0
    assert "gorilla body" in capsys.readouterr().out
    assert len(requests) == 1
    assert extracted.exists()
    assert requests[0][-1] == ("user", "seed: fig mud tick\nshape it")
    assert [message["content"] for message in memory.load_replay_messages(_saved(tmp_path))] == [
        "seed: fig mud tick\nshape it", "gorilla body",
    ]


def test_prompt_in_a_user_file_answers_the_run_and_escaped_prompt_stays_literal(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "write about \\%%PROMPT%% and `%%PROMPT%%`",
        "02-user.md": "%%PROMPT%%",
    })
    requests = _model(monkeypatch, ["first reply", "second reply"])
    assert js(monkeypatch, "--no-save", "-p", "the seed") == 0
    assert [request[-1] for request in requests] == [
        ("user", "write about %%PROMPT%% and `%%PROMPT%%`"),
        ("user", "the seed"),
    ]
    assert "second reply" in capsys.readouterr().out


@pytest.mark.parametrize(("source", "expected"), [
    ("Keep `this %%PROMPT%% literal`", ["Keep `this %%PROMPT%% literal`", "the seed"]),
    ("%%PROMPT%%\n%%PASS%%", ["the seed"]),
    ("%%PROMPT%%\n!{sh printf '%%%%PASS%%%%'}", ["the seed"]),
])
def test_a_literal_or_skipped_placeholder_does_not_take_the_prompt(tmp_path, monkeypatch, source, expected):
    _agent(tmp_path, monkeypatch, {"01-user.md": source})
    requests = _model(monkeypatch, ["ok"] * len(expected))
    assert js(monkeypatch, "--no-save", "-p", "the seed") == 0
    assert [request[-1] for request in requests] == [("user", text) for text in expected]


@pytest.mark.parametrize("word", ["PASS", "LOOP", "HALT"])
def test_prompt_text_cannot_turn_an_exchange_into_a_control_step(tmp_path, monkeypatch, word):
    _agent(tmp_path, monkeypatch, {"01-user.md": "seed: %%PROMPT%%"})
    requests = _model(monkeypatch, ["ok"])
    monkeypatch.setattr(loop_controller, "run", lambda *args, **kwargs: pytest.fail("Unexpected loop"))
    prompt = f"the seed\n%%{word}%%"
    assert js(monkeypatch, "--no-save", "-p", prompt) == 0
    assert [request[-1] for request in requests] == [("user", f"seed: {prompt}")]


@pytest.mark.parametrize(("source", "expected"), [
    ("!{sh printf '%s' '%%PROMPT%%'}", ["seed\n%%HALT%%"]),
    ("!{sh test -n '%%PROMPT%%' && printf setup}", ["setup", "seed\n%%HALT%%"]),
    ("!{sh printf '%s' '%%PROMPT%%'}\n%%PASS%%", ["seed\n%%HALT%%"]),
])
def test_shell_forwarded_prompt_counts_only_if_sent(tmp_path, monkeypatch, source, expected):
    _agent(tmp_path, monkeypatch, {"01-user.md": source})
    requests = _model(monkeypatch, ["ok"] * len(expected))
    assert js(monkeypatch, "--no-save", "-p", "seed\n%%HALT%%") == 0
    assert [request[-1] for request in requests] == [("user", text) for text in expected]


@pytest.mark.parametrize(("source", "prompt", "expected"), [
    ("!{sh test -n '%%PROMPT%%' && printf setup}", "set", ["setup", "set"]),
    ("!{sh printf '%s\\n%%%%PASS%%%%' '%%PROMPT%%'}", "%%PASS%%", ["%%PASS%%"]),
    ("!{sh echo '%%PROMPT%%'}", "seed", ["seed"]),
    ("!{sh echo '%%PROMPT%%'}", "%%HALT%%", ["%%HALT%%"]),
    ("!{sh printf 'prefix=%s' '%%PROMPT%%'}", "raw seed", ["prefix=raw seed"]),
    ("  ```!bash\n  printf '%s' '%%PROMPT%%'\n  ```", "%%HALT%%", ["  %%HALT%%"]),
])
def test_shell_prompt_provenance_comes_from_the_output_argument(tmp_path, monkeypatch, source, prompt, expected):
    _agent(tmp_path, monkeypatch, {"01-user.md": source})
    requests = _model(monkeypatch, ["ok"] * len(expected))
    run_capture = promptexpand.run_capture
    calls = []

    def capture(argv, **kwargs):
        calls.append(argv)
        return run_capture(argv, **kwargs)

    monkeypatch.setattr(promptexpand, "run_capture", capture)
    assert js(monkeypatch, "--no-save", "-p", prompt) == 0
    assert [request[-1] for request in requests] == [("user", text) for text in expected]
    assert len(calls) == 1


def test_headless_attachment_uses_room_left_after_startup(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening", "01-agent.md": "x " * 6_000})
    note = tmp_path / "note.txt"
    note.write_text("ATTACHMENT CONTENT", encoding="utf-8")
    requests = _model(monkeypatch, ["ok"])
    assert js(monkeypatch, "--extra", "CONTEXT_SIZE=1000", "--extra", "COMPACTION_AUTO=off", "--no-save",
              "--file", str(note), "-p", "seed") == 0
    [request] = requests
    assert request[-1][0] == "user"
    assert "ATTACHMENT CONTENT" not in request[-1][1]


def test_a_prompt_with_attachments_still_sends_its_turn(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "seed: %%PROMPT%%"})
    (tmp_path / "note.txt").write_text("NOTE BODY", encoding="utf-8")
    requests = _model(monkeypatch, ["one", "two"])
    assert js(monkeypatch, "--no-save", "-f", "note.txt", "-p", "the seed") == 0
    assert len(requests) == 2
    assert requests[0][-1] == ("user", "seed: the seed")
    assert "NOTE BODY" in requests[1][-1][1]


def test_without_prompt_the_builtin_is_empty_and_files_without_it_still_send_the_prompt(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening", "02-user.md": "[%%PROMPT%%]"})
    requests = _model(monkeypatch, ["one", "two"])
    assert js(monkeypatch, "--no-save", "-a", "voice") == 0
    assert [request[-1] for request in requests] == [("user", "opening"), ("user", "[]")]


def test_resume_keeps_seeded_history_without_duplicating_it(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "example", "01-agent.md": "example reply"})
    requests = _model(monkeypatch, ["first reply", "second reply"])
    assert js(monkeypatch, "--session", "seeded", "-p", "first") == 0
    assert js(monkeypatch, "--session", "seeded", "-p", "second") == 0
    assert len(requests) == 2
    saved = memory.load_replay_messages(_saved(tmp_path))
    assert [message["content"] for message in saved].count("example") == 1
    assert ("user", "example") in requests[1]
    assert ("assistant", "example reply") in requests[1]


def test_headless_resume_keeps_the_original_expanded_system_prompt(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    prompt = directory / "00-prompt.md"
    prompt.write_text("SYSTEM {{SESSION_CLOCK}}", encoding="utf-8")
    requests = _model(monkeypatch, ["opening reply", "first reply", "second reply"])
    monkeypatch.setenv("SESSION_CLOCK", "first")
    assert js(monkeypatch, "--session", "seeded", "-p", "first") == 0
    monkeypatch.setenv("SESSION_CLOCK", "second")
    prompt.write_text("CHANGED SYSTEM {{SESSION_CLOCK}}", encoding="utf-8")
    assert js(monkeypatch, "--session", "seeded", "-p", "second") == 0

    assert [request[0] for request in requests] == [("system", "SYSTEM first\n")] * 3
    assert memory.load_system_prompt(_saved(tmp_path)) == "SYSTEM first\n"


def test_headless_no_save_resume_leaves_the_saved_session_untouched(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {})
    requests = _model(monkeypatch, ["saved reply", "temporary reply"])
    assert js(monkeypatch, "--session", "seeded", "-p", "saved question") == 0
    session = _saved(tmp_path)
    before = session.read_bytes()

    assert js(monkeypatch, "--session", "seeded", "--no-save", "-p", "temporary question") == 0

    assert ("assistant", "saved reply") in requests[1]
    assert session.read_bytes() == before


def test_empty_headless_reply_does_not_reprint_a_previous_answer(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, ["previous answer", ""])
    assert js(monkeypatch, "--session", "seeded", "-p", "first question") == 0
    capsys.readouterr()

    rc = js(monkeypatch, "--session", "seeded", "-p", "second question")

    assert rc == 1
    assert "previous answer" not in capsys.readouterr().out


def test_repl_initializes_before_the_first_typed_message(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    cfg = from_env(session="seeded")
    requests = _model(monkeypatch, ["opening reply", "typed reply"])
    run_async(monkeypatch, cfg, ["typed"])
    assert [request[-1] for request in requests] == [("user", "opening"), ("user", "typed")]
    assert [message["content"] for message in memory.load_replay_messages(cfg.session_file)] == [
        "opening", "opening reply", "typed", "typed reply",
    ]


def test_a_project_agent_replaces_the_lower_one_manifest_and_all(tmp_path):
    repo, global_root, project = (tmp_path / name for name in ("repo", "global", "project"))
    for root in (repo, project):
        (root / "voice").mkdir(parents=True)
    (repo / "voice" / "agent.yaml").write_text("model: lower-model\n", encoding="utf-8")
    (repo / "voice" / "01-user.md").write_text("LOWER", encoding="utf-8")
    (project / "voice" / "01-user.md").write_text("PROJECT", encoding="utf-8")
    spec = persona.load_agent_prompt_spec("voice", (repo, global_root, project))
    assert spec.model == ""
    assert [exchange.user for exchange in spec.exchanges] == ["PROJECT"]


def test_duplicate_numeric_role_is_an_error(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {"1-user.md": "one", "01-user.md": "another"})
    with pytest.raises(ValueError):
        persona.load_prompt_spec(directory)


def test_failed_startup_persists_its_prompt_without_sending_the_cli_prompt(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    requests = _model(monkeypatch, [RuntimeError("offline failure")])
    assert js(monkeypatch, "--session", "seeded", "-p", "now") == 1
    assert requests[0][-1] == ("user", "opening")
    assert [message["content"] for message in memory.load_replay_messages(_saved(tmp_path))] == ["opening"]


@pytest.mark.parametrize("agent_id", ["worker", "team/worker"])
def test_task_agents_initialize_their_own_session(tmp_path, monkeypatch, agent_id):
    directory = _agent(tmp_path, monkeypatch, {})
    full = f"subagents/{agent_id}"
    worker = directory.parent.joinpath(*full.split("/"))
    worker.mkdir(parents=True)
    (worker / "01-user.md").write_text("%%CURRENT_SESSION_AGENT%%", encoding="utf-8")
    (worker / "01-agent.md").write_text("%%CURRENT_SESSION%%", encoding="utf-8")
    cfg = from_env(session="seeded")
    context = ToolContext(cwd=tmp_path)
    context.config = cfg
    requests = _model(monkeypatch, ["done"])
    result = task(["work"], agent_id=agent_id, context=context)
    assert "done" in result
    [child_session] = list((session_store.chat_of(cfg.session_file) / "agents").glob("*/session.jsonl"))
    name = session_store.display_name(child_session)
    assert requests[0][1:3] == [("user", full), ("assistant", name)]
    assert [message["content"] for message in memory.load_replay_messages(child_session)][:2] == [full, name]


def test_benchmarks_use_examples_in_each_fresh_context(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "example", "01-agent.md": "example reply",
        "02-benchmark.md": "benchmark one", "03-benchmark.md": "benchmark two",
    })
    requests = _model(monkeypatch, ["first", "second"])
    assert cli.main(["--bench", "voice", "-q"]) == 0
    assert requests == [
        [("system", "SYSTEM\n"), ("user", "example"), ("assistant", "example reply"), ("user", "benchmark one")],
        [("system", "SYSTEM\n"), ("user", "example"), ("assistant", "example reply"), ("user", "benchmark two")],
    ]
    # The setup exchange and each benchmark are saved as chats of one bench run.
    chats = [path.parent for path in session_store.folder_for(tmp_path).glob("*/*/session.jsonl")]
    assert sorted(chat.name for chat in chats) == ["voice-02-benchmark", "voice-03-benchmark", "voice-setup"]
    assert len({chat.parent for chat in chats}) == 1 and session_store.chat_kind(chats[0].parent.name) == "bench"


@pytest.mark.parametrize("args", [[], ["--agent", "voice"]])
def test_benchmark_files_select_bench_mode_without_a_flag_or_prompt(tmp_path, monkeypatch, args):
    _agent(tmp_path, monkeypatch, {"01-benchmark.md": "measure me"})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    requests = _model(monkeypatch, ["measured"])
    assert cli.main([*args, "-q"]) == 0
    assert requests[0][-1] == ("user", "measure me")
    chats = [path.parent for path in session_store.folder_for(tmp_path).glob("*/*/session.jsonl")]
    assert len(chats) == 1 and session_store.chat_kind(chats[0].parent.name) == "bench"


def test_even_an_empty_benchmark_file_prevents_entering_repl(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-benchmark.md": ""})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(screen, "build_app", lambda **kwargs: pytest.fail("entered REPL"))
    assert cli.main([]) == 2


def test_exchange_files_run_as_a_one_shot_without_a_prompt(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"01-user.md": "first step", "02-user.md": "last step"})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(screen, "build_app", lambda **kwargs: pytest.fail("entered REPL"))
    requests = _model(monkeypatch, ["first reply", "last reply"])
    assert cli.main(["--session", "seeded", "-q"]) == 0
    assert [request[-1] for request in requests] == [("user", "first step"), ("user", "last step")]
    assert capsys.readouterr().out.strip() == "last reply"
    assert [message["content"] for message in memory.load_replay_messages(_saved(tmp_path))] == [
        "first step", "first reply", "last step", "last reply",
    ]


def test_exchange_files_with_a_prompt_send_it_after_them_and_exit(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"01-user.md": "the workflow"})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(screen, "build_app", lambda **kwargs: pytest.fail("entered REPL"))
    requests = _model(monkeypatch, ["workflow reply", "opinion"])
    assert cli.main(["-p", "your opinion", "-q"]) == 0
    assert [request[-1] for request in requests] == [("user", "the workflow"), ("user", "your opinion")]
    assert capsys.readouterr().out.strip() == "opinion"


def test_resumed_session_with_exchange_files_opens_the_repl(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "the workflow"})
    _model(monkeypatch, ["workflow reply"])
    assert js(monkeypatch, "--session", "seeded") == 0
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    class EnteredRepl(Exception):
        pass

    def entered(**kwargs):
        raise EnteredRepl
    monkeypatch.setattr(screen, "build_app", entered)
    with pytest.raises(EnteredRepl):
        cli.main(["--session", "seeded"])
    # A REPL whose screen never opened leaves no supervisor on its closed
    # loop for a later task() in this process to schedule onto.
    assert supervisor.get_current() is None


def test_benchmark_expansion_happens_after_its_setup(tmp_path, monkeypatch):
    marker = tmp_path / "ready"
    _agent(tmp_path, monkeypatch, {
        "01-user.md": f"!{{sh printf ready > '{marker}'; printf opening}}",
        "02-benchmark.md": f"!{{sh cat '{marker}'}}",
    })
    requests = _model(monkeypatch, ["opening reply", "benchmark reply"])
    assert cli.main(["--bench", "voice", "-q"]) == 0
    assert [request[-1] for request in requests] == [("user", "opening"), ("user", "ready")]


def test_malformed_benchmark_reports_a_load_error(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-benchmark.md": "---\nmax_tokens: [\n---\nproblem"})
    assert cli.main(["--bench", "voice", "-q"]) == 2


def test_global_benchmark_agent_is_automatically_selected(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {"01-benchmark.md": "global benchmark"})
    global_directory = Path.home() / ".js" / "etc" / "agents" / "voice"
    global_directory.parent.mkdir(parents=True)
    directory.rename(global_directory)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    requests = _model(monkeypatch, ["done"])
    assert cli.main(["-q"]) == 0
    assert requests[0][-1] == ("user", "global benchmark")


def test_project_agent_does_not_read_lower_benchmark_files(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "project opening", "01-agent.md": "project reply"})
    global_directory = Path.home() / ".js" / "etc" / "agents" / "voice"
    global_directory.mkdir(parents=True)
    (global_directory / "01-benchmark.md").write_text("GLOBAL BENCHMARK", encoding="utf-8")
    requests = _model(monkeypatch, ["done"])
    assert cli.main(["-p", "typed", "-q"]) == 0
    assert requests[0][-1] == ("user", "typed")
    assert requests[0][1:3] == [("user", "project opening"), ("assistant", "project reply")]


@pytest.mark.parametrize("repl", [False, True])
def test_transcript_keeps_startup_exchanges_in_conversation_order(tmp_path, monkeypatch, repl):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening prompt"})
    monkeypatch.setenv("JS_TRANSCRIPT_LOG_DIR", str(tmp_path / "transcript"))
    _model(monkeypatch, ["opening reply", "typed reply"])
    if repl:
        run_async(monkeypatch, from_env(session="seeded"), ["typed prompt"])
    else:
        assert js(monkeypatch, "--session", "seeded", "-p", "typed prompt") == 0
    logs = (tmp_path / "transcript" / "seeded.log").read_text(encoding="utf-8")
    assert logs.index("opening prompt") < logs.index("opening reply") < logs.index("typed prompt") < logs.index("typed reply")


def test_repl_shows_the_generated_startup_reply(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    _model(monkeypatch, ["VISIBLE_OPENING_REPLY"])
    run_async(monkeypatch, from_env(session="seeded"), [])
    assert "VISIBLE_OPENING_REPLY" in capsys.readouterr().out


@pytest.mark.parametrize("resume_exchanges", [0, 2])
def test_repl_displays_each_fired_message_and_reply(tmp_path, monkeypatch, capsys, resume_exchanges):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "first startup prompt",
        "02-user.md": "second startup prompt",
    })
    cfg = from_env(session="seeded")
    cfg.settings["RESUME_EXCHANGES"] = resume_exchanges
    _model(monkeypatch, ["first startup reply", "second startup reply"])

    run_async(monkeypatch, cfg, [])

    output = capsys.readouterr().out
    assert output.index("first startup prompt") < output.index("first startup reply")
    assert output.index("first startup reply") < output.index("second startup prompt")
    assert output.index("second startup prompt") < output.index("second startup reply")
    # Drawn as they happen, not again from the resume view.
    assert output.count("first startup prompt") == 1
    assert output.count("second startup reply") == 1


def test_debug_prompt_mode_shows_each_user_line_ahead_of_its_reply(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"01-user.md": "startup prompt"})
    _model(monkeypatch, ["startup reply", "typed reply"])
    assert js(monkeypatch, "--session", "seeded", "--debug", "-p", "typed prompt") == 0
    output = capsys.readouterr().out
    assert output.index("startup prompt") < output.index("startup reply")
    assert output.index("startup reply") < output.index("typed prompt")
    assert output.index("typed prompt") < output.index("typed reply")


def test_plain_prompt_mode_prints_only_the_answer(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"01-user.md": "startup prompt"})
    _model(monkeypatch, ["startup reply", "typed reply"])
    assert js(monkeypatch, "--session", "seeded", "-p", "typed prompt") == 0
    output = capsys.readouterr().out
    assert "typed reply" in output
    assert "typed prompt" not in output
    assert "startup prompt" not in output


def test_benchmarks_never_write_to_a_session_selected_by_environment(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "opening %%CURRENT_SESSION_FULLPATH%%", "02-benchmark.md": "benchmark",
    })
    cfg = from_env(session="valuable")
    memory.append_message(cfg.session_file, {"role": "user", "content": "valuable question"})
    memory.append_message(cfg.session_file, {"role": "assistant", "content": "valuable reply"})
    before = cfg.session_file.read_bytes()
    restore = session_store.restore_rotated

    def restore_other(session_file):
        assert session_file != cfg.session_file
        return restore(session_file)

    monkeypatch.setattr(session_store, "restore_rotated", restore_other)
    monkeypatch.setenv("JS_SESSION", "valuable")
    requests = _model(monkeypatch, ["opening reply", "benchmark reply"])
    assert cli.main(["--bench", "voice", "-q"]) == 0
    assert cfg.session_file.read_bytes() == before
    role, text = requests[0][-1]
    assert role == "user"
    setup_session = Path(text.removeprefix("opening "))
    assert setup_session != cfg.session_file
    assert setup_session.is_file()
    assert memory.load_replay_messages(setup_session)[0]["content"] == text


def test_startup_reply_records_effective_reasoning_when_the_following_turn_fails(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    _model(monkeypatch, ["opening reply", RuntimeError("following turn failed")])
    assert js(monkeypatch, "--session", "seeded", "--reasoning", "high", "-p", "now") == 1
    assert last_stamp(_saved(tmp_path))["reasoning"] == "high"


def test_seeded_reply_stamp_follows_model_and_provider_overrides(tmp_path, monkeypatch):
    """The stamp names the model the turn runs with, not cfg's, when a caller
    passes `model_override`/`provider_id_override`."""
    import asyncio
    from types import SimpleNamespace

    from js import agent_messages

    directory = _agent(tmp_path, monkeypatch, {"01-user.md": "example", "01-agent.md": "example reply"})
    cfg = from_env(session="seeded")
    spec = persona.load_prompt_spec(directory)
    messages: list[dict] = []
    telemetry = SimpleNamespace(transcript_log=None)
    asyncio.run(agent_messages.initialize(
        cfg, spec, messages, telemetry,
        model_override="other-model", provider_id_override="other-provider",
    ))
    stamp = last_stamp(cfg.session_file)
    assert stamp["model"] == "other-model"
    assert stamp["provider"] == "other-provider"


def _setup_and_two_benchmarks(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "01-user.md": "warm up",
        "02-benchmark.md": "benchmark one", "03-benchmark.md": "benchmark two",
    })
    return _model(monkeypatch, ["warmed", "first", "second"])


def test_benchmark_setup_turn_runs_once_and_every_benchmark_starts_from_it(tmp_path, monkeypatch):
    requests = _setup_and_two_benchmarks(tmp_path, monkeypatch)
    assert cli.main(["--bench", "voice", "-q"]) == 0
    setup = [("system", "SYSTEM\n"), ("user", "warm up")]
    assert requests == [
        setup,
        [*setup, ("assistant", "warmed"), ("user", "benchmark one")],
        [*setup, ("assistant", "warmed"), ("user", "benchmark two")],
    ]


def test_benchmark_stats_count_only_the_benchmark_turn(tmp_path, monkeypatch):
    _setup_and_two_benchmarks(tmp_path, monkeypatch)
    out = tmp_path / "stats.json"
    assert cli.main(["--bench", "voice", "-q", "--stats-json", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [row["calls"] for row in payload["benchmarks"]] == [1, 1]
    assert payload["setup"]["calls"] == 1


def test_pass_sends_nothing_and_the_next_user_file_runs(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {
        "1-user.md": "one",
        "2-user.md": "!{sh echo checked; echo '%%PASS%%'}",
        "2-agent.md": "never recorded",
        "3-user.md": "three",
    })
    requests = _model(monkeypatch, ["first", "third", "done"])
    assert js(monkeypatch, "--session", "seeded", "-p", "now") == 0
    assert [request[-1] for request in requests] == [("user", "one"), ("user", "three"), ("user", "now")]
    assert [message["content"] for message in memory.load_replay_messages(_saved(tmp_path))] == [
        "one", "first", "three", "third", "now", "done",
    ]


def test_halt_ends_the_run_before_later_files_and_the_prompt(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"1-user.md": "one", "2-user.md": "why\n%%HALT%%\n", "3-user.md": "three"})
    requests = _model(monkeypatch, ["first"])
    assert js(monkeypatch, "--session", "seeded", "-p", "now") == 0
    assert [request[-1] for request in requests] == [("user", "one")]


def test_halt_as_the_first_step_needs_no_answer(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"1-user.md": "%%HALT%%"})
    requests = _model(monkeypatch, [])
    assert js(monkeypatch, "--session", "seeded") == 0
    assert requests == []


def test_a_control_word_above_the_last_line_is_text(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"1-user.md": "%%HALT%%\nis a word"})
    requests = _model(monkeypatch, ["first"])
    assert js(monkeypatch, "--session", "seeded") == 0
    assert requests[0][-1] == ("user", "%%HALT%%\nis a word")


def test_loop_reads_the_saved_turn_then_repeats_the_command_line(tmp_path, monkeypatch):
    seen = tmp_path / "seen"
    _agent(tmp_path, monkeypatch, {
        "1-user.md": "build",
        "2-user.md": f"!{{sh grep -c built '%%CURRENT_SESSION_FULLPATH%%' > '{seen}'}}\n%%LOOP%%",
    })
    requests = _model(monkeypatch, ["built"])
    repeated = []

    def repeat(argv, limit, **kwargs):
        repeated.append((argv, limit, kwargs["while_looping"]))
        return 0

    monkeypatch.setattr(loop_controller, "run", repeat)
    assert js(monkeypatch, "--session", "seeded") == 0
    assert [request[-1] for request in requests] == [("user", "build")]
    assert seen.read_text().strip() == "1"
    assert repeated == [([], "", True)]


@pytest.mark.parametrize(("word", "code"), [("LOOP", loop_controller.LOOP_EXIT), ("HALT", loop_controller.HALT_EXIT)])
def test_a_run_the_loop_started_exits_with_the_word_and_drops_its_marker(tmp_path, monkeypatch, word, code):
    _agent(tmp_path, monkeypatch, {"1-user.md": "!{sh printenv JS_LOOP_CHILD}\n%%" + word + "%%"})
    _model(monkeypatch, [])
    monkeypatch.setenv("JS_LOOP_CHILD", "1")
    assert js(monkeypatch, "--session", "seeded") == code
    assert "JS_LOOP_CHILD" not in os.environ


def test_exchanges_are_the_prompt_when_stdin_is_not_a_terminal_and_empty(tmp_path, monkeypatch):
    import io

    _agent(tmp_path, monkeypatch, {"1-user.md": "one"})
    requests = _model(monkeypatch, ["first"])
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))
    assert cli.main(["--session", "seeded"]) == 0
    assert [request[-1] for request in requests] == [("user", "one")]


def _repeats(monkeypatch):
    """Each repeat the loop controller starts, as {"argv", "env", "stdin"}; each ends
    without asking for another."""
    from types import SimpleNamespace

    repeats = []

    def start(command, **kwargs):
        repeat = {"argv": command[3:], "env": kwargs["env"]}
        repeats.append(repeat)
        return SimpleNamespace(communicate=lambda input=None: repeat.update(stdin=input), returncode=0)

    monkeypatch.setattr(loop_controller.subprocess, "Popen", start)
    return repeats


def test_a_repeat_gets_the_prompt_the_first_run_read_from_stdin(tmp_path, monkeypatch):
    import io

    _agent(tmp_path, monkeypatch, {"1-user.md": "%%LOOP%%"})
    _model(monkeypatch, [])
    repeats = _repeats(monkeypatch)
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"piped prompt")))
    assert cli.main(["-p", "-"]) == 0
    assert [repeat["stdin"] for repeat in repeats] == [b"piped prompt"]


@pytest.mark.parametrize("option", [["-s", "seeded"], ["--session=seeded"], ["--session-key", "key"]])
def test_a_repeat_runs_in_a_fresh_session(tmp_path, monkeypatch, option):
    from js import command_line

    _agent(tmp_path, monkeypatch, {"1-user.md": "%%LOOP%%"})
    _model(monkeypatch, [])
    repeats = _repeats(monkeypatch)
    assert js(monkeypatch, *option, "-m", "offline-test-model") == 0
    assert len(repeats) == 1
    repeated = command_line.parser().parse_args(repeats[0]["argv"])
    assert repeated.model == "offline-test-model"
    assert repeated.session is None and repeated.session_key is None


def test_a_repeat_does_not_take_the_session_named_in_the_environment(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {"1-user.md": "%%LOOP%%"})
    _model(monkeypatch, [])
    repeats = _repeats(monkeypatch)
    monkeypatch.setenv("JS_SESSION", "seeded")
    assert js(monkeypatch, "-p", "now") == 0
    assert len(repeats) == 1
    assert "JS_SESSION" not in repeats[0]["env"]


def _json_lines(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _one_result(records, flag):
    """The run's result, after checking it is the only one ``flag`` printed."""
    if flag == "--json":
        assert len(records) == 1
        return records[0]
    assert [record["type"] for record in records].count("end") == 1
    assert records[-1]["type"] == "end"
    return records[-1]


def _repeat_cli(*args, stdin=b""):
    env = {**os.environ, "JS_MODEL_CATALOG_AUTO_REFRESH": "0", "JS_PROVIDER": "openai",
           "JS_BASE_URL": "http://127.0.0.1:1", "JS_API_KEY": "offline", "JS_RETRY_COUNT_MAX": "0",
           "JS_LOOP_FAILURES_MAX": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "js", *args], input=stdin, capture_output=True, timeout=20,
        env=env,
    )
    assert result.returncode == 0, result.stderr.decode("latin-1")
    return result.stdout


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
def test_counted_control_loop_repeats_saved_startup_in_a_fresh_session(tmp_path, monkeypatch, flag):
    sessions = tmp_path / "sessions"
    _agent(tmp_path, monkeypatch, {
        "1-user.md": "setup %%PROMPT%%",
        "1-agent.md": "seeded answer",
        "2-user.md": f"!{{sh echo '%%CURRENT_SESSION_FULLPATH%%' >> '{sessions}'; echo '%%LOOP%%'}}",
    })
    (tmp_path / ".env").write_text("JS_SESSION=from-dotenv\n")
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    stdout = _repeat_cli("--loop", "2", "--session", "café", "-p", "-", flag, stdin=b"caf\xe9")
    first, second = map(Path, sessions.read_text().splitlines())
    assert first.parent.name == "café"
    assert second.parent.name not in ("café", "from-dotenv")
    for journal in (first, second):
        assert [message["content"] for message in memory.load_replay_messages(journal)] == [
            "setup café", "seeded answer",
        ]
    records = _json_lines(stdout.decode("latin-1"))
    result = _one_result(records, flag)
    assert result["ok"] is True
    assert result["session"] == second.parent.name
    if flag == "--json-stream":
        assert [record["id"] for record in records if record["type"] == "start"] == [
            first.parent.name, second.parent.name,
        ]


@pytest.mark.parametrize("selector", [("--last", "-p", "-"), ("-lp",), ("-lp=literal prompt",)])
def test_control_loop_leaves_the_last_session_and_replays_the_prompt(tmp_path, monkeypatch, selector):
    sessions = tmp_path / "sessions"
    agent = _agent(tmp_path, monkeypatch, {"1-user.md": "%%HALT%%"})
    _repeat_cli("--session", "previous")
    (agent / "1-user.md").write_text("setup %%PROMPT%%")
    (agent / "1-agent.md").write_text("seeded answer")
    (agent / "2-user.md").write_text(
        f"!{{sh echo '%%CURRENT_SESSION_FULLPATH%%' >> '{sessions}'; "
        "[ '%%CURRENT_SESSION%%' = previous ] && echo '%%LOOP%%' || echo '%%HALT%%'}"
    )
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    _repeat_cli(*selector, stdin=b"caf\xe9")
    first, second = map(Path, sessions.read_text().splitlines())
    assert first.parent.name == "previous"
    assert second != first
    prompt = "literal prompt\n\ncafé" if selector[0].startswith("-lp=") else "café"
    for journal in (first, second):
        assert memory.load_replay_messages(journal)[0]["content"] == f"setup {prompt}"


def test_control_loop_keeps_the_agent_lock_through_its_repeat(tmp_path, monkeypatch):
    probes = tmp_path / "lock-probes"
    lock = tmp_path / "home" / ".js" / "var" / "cache" / "agents" / "voice" / "run.lock"
    probe = tmp_path / "probe-lock.py"
    probe.write_text(
        "import fcntl, sys\n"
        "with open(sys.argv[1], 'a') as lock:\n"
        "    try:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    except BlockingIOError:\n"
        "        sys.exit(1)\n"
    )
    command = [sys.executable, str(probe), str(lock)]
    _agent(tmp_path, monkeypatch, {
        "1-user.md": (
            f"!{{sh {shlex.join(command)}; echo $? >> '{probes}'; "
            "[ '%%CURRENT_SESSION%%' = first ] && echo '%%LOOP%%' || echo '%%HALT%%'}"
        ),
    })
    _repeat_cli("--lock", "--session", "first", "-p", "unused")
    assert probes.read_text().splitlines() == ["1", "1"]
    subprocess.run(command, check=True, timeout=5)


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
def test_a_halt_is_reported_as_a_successful_run(tmp_path, monkeypatch, capsys, flag):
    _agent(tmp_path, monkeypatch, {"1-user.md": "%%HALT%%"})
    _model(monkeypatch, [])
    assert js(monkeypatch, flag) == 0
    result = _one_result(_json_lines(capsys.readouterr().out), flag)
    assert result["ok"] is True
    assert result["exit_code"] == 0


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
def test_a_looped_run_prints_one_result_for_the_whole_loop(tmp_path, monkeypatch, capfd, flag):
    runs = tmp_path / "runs"
    step = tmp_path / "step.sh"
    # The first two runs end on LOOP, the third on HALT.
    step.write_text(f"echo x >> '{runs}'\n"
                    f"[ $(wc -l < '{runs}') -ge 3 ] && echo '%%HALT%%' || echo '%%LOOP%%'\n")
    _agent(tmp_path, monkeypatch, {"1-user.md": f"!{{sh sh '{step}'}}"})
    _model(monkeypatch, [])
    # The repeats are js processes of their own; none of them refreshes the catalog.
    monkeypatch.setenv("JS_MODEL_CATALOG_AUTO_REFRESH", "0")
    assert js(monkeypatch, flag) == 0
    assert len(runs.read_text().splitlines()) == 3
    result = _one_result(_json_lines(capfd.readouterr().out), flag)
    assert result["ok"] is True
    assert result["exit_code"] == 0
