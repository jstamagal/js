"""--bench mode: persona benchmark loading, max_tokens resolution, stats emit."""

from __future__ import annotations

import json
from pathlib import Path

import ai
import ai.types.usage
import pytest

from js import bench, cli, memory, paths, persona, run_assembly, session_store
from js.config import InvocationSources
from js.model_client import ModelStreamResult


def _write_agent(root: Path) -> Path:
    """A joker-shaped agent dir: persona prompts + a tools manifest with a
    max_tokens default + four benchmarks exercising every max_tokens case."""
    d = root / ".js" / "etc" / "agents" / "jokertest"
    d.mkdir(parents=True)
    (d / "agent.yaml").write_text("max_tokens: 4096\ntools:\n  - read:lazy\n", encoding="utf-8")
    (d / "01-prompt.md").write_text("# Role\nYou answer tersely.", encoding="utf-8")
    (d / "02-prompt.md").write_text("PWD is {{PWD}}", encoding="utf-8")
    (d / "02-benchmark.md").write_text("---\nmax_tokens: 512\n---\n\nName 5 facts about Germany.", encoding="utf-8")
    (d / "03-benchmark.md").write_text("---\nmax_tokens: -1\n---\n\nUncapped one.", encoding="utf-8")
    (d / "04-benchmark.md").write_text("No frontmatter — inherits the agent default.", encoding="utf-8")
    (d / "01-benchmark.md").write_text("---\nmax_tokens: 256\n---\n\nFirst by sort order.", encoding="utf-8")
    return d


def test_load_benchmarks_orders_and_parses(tmp_path):
    d = _write_agent(tmp_path)
    benches = persona.load_benchmarks(d)

    # Sorted by filename, so 01 before 02/03/04.
    assert [b.name for b in benches] == ["01-benchmark", "02-benchmark", "03-benchmark", "04-benchmark"]
    by_name = {b.name: b for b in benches}
    assert by_name["01-benchmark"].max_tokens == 256 and by_name["01-benchmark"].max_tokens_set
    assert by_name["02-benchmark"].max_tokens == 512 and by_name["02-benchmark"].max_tokens_set
    # -1 coerces to None (uncapped) but the key WAS set.
    assert by_name["03-benchmark"].max_tokens is None and by_name["03-benchmark"].max_tokens_set
    # No frontmatter at all -> not set, falls back to agent default downstream.
    assert by_name["04-benchmark"].max_tokens is None and not by_name["04-benchmark"].max_tokens_set
    assert by_name["02-benchmark"].prompt == "Name 5 facts about Germany."


def test_benchmark_bodies_excluded_from_persona(tmp_path):
    d = _write_agent(tmp_path)
    spec = persona.load_prompt_spec(d)
    # Persona = the NN-prompt.md files only; no benchmark body leaks in.
    assert "Name 5 facts about Germany." not in spec.system
    assert "First by sort order." not in spec.system
    assert "You answer tersely." in spec.system
    assert "{{PWD}}" in spec.system  # raw here; expansion happens in _expand_spec
    # Agent-default max_tokens parsed off the tools manifest.
    assert spec.max_output_tokens == 4096


def _stream_stub(captured_max: list):
    def stub(*, max_output_tokens, **kwargs):
        captured_max.append(max_output_tokens)
        return ModelStreamResult(
            text="ok answer",
            tool_calls=[],
            reasoning="",
            usage=ai.types.usage.Usage(input_tokens=100, output_tokens=20),
            finish_reason="stop",
            assistant_message=ai.assistant_message("ok answer"),
            first_token_s=0.05,
            elapsed_s=0.5,
        )
    return stub


def _bench(agent: str, *, stats_json: str | None = None, stats_csv: str | None = None) -> int:
    return bench.run_bench(
        agent, model=None, reasoning=None, maxout=None, quiet=True,
        sources=InvocationSources(),
        stats_json=stats_json, stats_csv=stats_csv,
    )


def test_bench_flag_runs_the_named_agent(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(bench, "run_bench", lambda agent, **kwargs: calls.append((agent, kwargs["quiet"], kwargs["stats_json"])) or 0)

    assert cli.main(["--bench", "jokertest", "-q", "--stats-json", "out.json"]) == 0
    assert calls == [(["jokertest"], True, "out.json")]


def test_run_bench_writes_stats_and_resolves_max_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    (tmp_path / ".js").mkdir(exist_ok=True)
    (tmp_path / ".js" / "jsrc").write_text("set MODEL deepseek/deepseek-v4-flash\n", encoding="utf-8")

    captured: list = []
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub(captured))

    out = tmp_path / "stats.json"
    rc = _bench("jokertest", stats_json=str(out))
    assert rc == 0

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["agent"] == "jokertest"
    rows = {r["name"]: r for r in payload["benchmarks"]}
    assert set(rows) == {"01-benchmark", "02-benchmark", "03-benchmark", "04-benchmark"}

    # max_tokens resolution: explicit > -1(None) > agent default(4096).
    assert rows["01-benchmark"]["max_tokens"] == 256
    assert rows["02-benchmark"]["max_tokens"] == 512
    assert rows["03-benchmark"]["max_tokens"] is None
    assert rows["04-benchmark"]["max_tokens"] == 4096
    # …and that those caps actually reached the model layer (order = sorted).
    # -1 is uncapped: no cap is sent, NOT the 4096 agent default.
    assert captured[0] == 256 and captured[1] == 512 and captured[3] == 4096
    assert captured[2] is None

    # Stats math: 20 tok in the 0.45 s after the first one; ttft surfaced.
    assert rows["02-benchmark"]["output_tokens"] == 20
    assert rows["02-benchmark"]["tok_per_s"] == pytest.approx(20 / 0.45, abs=0.001)
    assert rows["02-benchmark"]["ttft_s"] == 0.05
    assert rows["02-benchmark"]["ok"] is True
    # Each benchmark is a chat of its own in the run's directory, kind bench,
    # in the start directory's project, holding only its own prompt: none
    # sees another.
    run = session_store.project_folder(tmp_path) / payload["session"]
    assert session_store.chat_kind(run.name) == "bench"
    chats = {row["session"]: session_store.project_folder(tmp_path) / row["session"] for row in rows.values()}
    assert len(chats) == 4
    for row in rows.values():
        chat = chats[row["session"]]
        assert chat.parent == run
        assert chat.name == f"jokertest-{row['name']}"
        assert memory.bench_result(chat / "session.jsonl") == json.loads(json.dumps(row))
        assert not {"screen.log", "debug.log"} & {entry.name for entry in chat.iterdir()}
        users = [message["content"] for message in memory.load_replay_messages(chat / "session.jsonl")
                 if message["role"] == "user"]
        assert users == [row["prompt"]]
    assert not list(paths.logs_root().rglob("*"))


def test_run_bench_csv_has_one_row_per_benchmark(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))

    out = tmp_path / "stats.csv"
    rc = _bench("jokertest", stats_csv=str(out))
    assert rc == 0
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert lines[0].startswith("name,prompt,max_tokens")
    assert len(lines) == 1 + 4  # header + four benchmarks


def test_bench_requires_benchmark_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    d = tmp_path / ".js" / "etc" / "agents" / "noBench"
    d.mkdir(parents=True)
    (d / "01-prompt.md").write_text("hi", encoding="utf-8")
    assert _bench("noBench") == 2


def test_failed_benchmark_returns_failure_and_keeps_all_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)

    def fail(**kwargs):
        raise RuntimeError("offline model failure")

    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", fail)
    out = tmp_path / "stats.json"
    rc = _bench("jokertest", stats_json=str(out))

    rows = json.loads(out.read_text(encoding="utf-8"))["benchmarks"]
    assert len(rows) == 4
    assert all(row["ok"] is False for row in rows)
    assert rc == 1


def test_bench_tools_keep_telemetry_order_and_unknown_marker(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    async def turn(cfg, system, messages, telemetry, **kw):
        assert kw["trace_override"] is True
        assert cfg.settings["REASONING_DISPLAY"] == 3
        assert cfg.settings["TOOLS_DISPLAY"] == 3
        assert cfg.settings["MARKDOWN"] is False
        for kind, name in [("tool_ok", "read"), ("tool_error", "write"),
                           ("tool_exception", "write"), ("tool_unknown", "shell"),
                           ("tool_invalid", "invalid"), ("tool_call_refused", "refused")]:
            telemetry.event(kind, tool=name)
        print("visible tool results")
        messages.append({"role": "assistant", "content": "answer"})
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    assert cli.main(["--bench", "jokertest"]) == 0
    out = capsys.readouterr().out
    assert "visible tool results" in out
    payload = json.loads(out[out.index('{'):])
    row = payload["benchmarks"][0]
    assert row["tools"] == ["read", "write", "write", "?shell", "invalid", "refused"]
    assert {"agent", "model", "provider", "session", "benchmarks"} == payload.keys()
    assert {"name", "agent", "prompt", "max_tokens", "ok", "error", "calls", "prompt_tokens", "output_tokens",
            "cached_tokens", "ttft_s", "stream_s", "tok_per_s", "wall_s", "finish_reason", "tools",
            "resumed", "session"} == row.keys()


def test_plain_bench_json_and_json_stream_share_payload(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))
    assert cli.main(["--bench", "jokertest"]) == 0
    raw = capsys.readouterr().out
    plain = json.loads(raw[raw.rindex("\n{") + 1:])
    assert cli.main(["--bench", "jokertest", "--json"]) == 0
    final = json.loads(capsys.readouterr().out)
    assert cli.main(["--bench", "jokertest", "--json-stream"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[0]["type"] == "start"
    end = events[-1]
    assert end.pop("type") == "end"
    for payload in (plain, final, end):
        # Each run is a run directory of its own.
        payload.pop("session")
        for row in payload["benchmarks"]:
            row.pop("wall_s")
            # Each run saves its benchmarks as chats of its own.
            row.pop("session")
    assert plain == final == end


def test_bench_parallel_calls_keep_model_order_and_full_output(tmp_path, monkeypatch, capsys):
    import threading

    from js import runtime
    from js.model_client import ModelToolCall
    from js.toolkit.core import Tool, ToolContext
    from js.toolkit.registry import ToolRegistry

    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    for path in agent.glob("*-benchmark.md"):
        if path.name != "01-benchmark.md":
            path.unlink()
    (agent / "agent.yaml").write_text("tools: ['*:eager']\n")
    finished = threading.Event()
    completed = []
    def slow(context):
        assert finished.wait(5)
        completed.append("slow")
        return "\n".join(f"full-output-{i}" for i in range(40))
    def fast(context):
        completed.append("fast")
        finished.set()
        return "fast output"
    registry = ToolRegistry((Tool("slow", "slow", slow, {}, aliases=("slow_alias",), read_only=True),
                             Tool("fast", "fast", fast, {}, read_only=True)), {"slow_alias": "slow"})
    monkeypatch.setattr(run_assembly, "registry_for", lambda cfg: registry)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))
    calls = 0
    def stream(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            tool_calls = [ModelToolCall(id="s", name="slow_alias", arguments="{}"),
                          ModelToolCall(id="f", name="fast", arguments="{}")]
            return ModelStreamResult(
                text="", tool_calls=tool_calls, reasoning="", usage=None, finish_reason="tool_calls",
                assistant_message=ai.types.messages.Message(role="assistant", parts=[
                    ai.types.messages.ToolCallPart(tool_call_id=c.id, tool_name=c.name, tool_args=c.arguments)
                    for c in tool_calls]),
            )
        kw["on_reasoning"]("full bench reasoning")
        kw["on_text"]("**raw markdown**")
        return ModelStreamResult(text="**raw markdown**", tool_calls=[], reasoning="full bench reasoning", usage=None,
                                 finish_reason="stop", assistant_message=ai.assistant_message("**raw markdown**"))
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    assert cli.main(["--bench", "jokertest", "--extra", "PARALLEL_TOOLS_MAX=2",
                     "--extra", "REASONING_DISPLAY=0", "--extra", "TOOLS_DISPLAY=0",
                     "--extra", "TOOLS_PREVIEW_LINES=1", "--extra", "MARKDOWN=on"]) == 0
    captured = capsys.readouterr()
    assert completed == ["fast", "slow"]
    assert "full-output-39" in captured.out
    assert "**raw markdown**" in captured.out
    assert "full bench reasoning" in captured.err
    payload = json.loads(captured.out[captured.out.rindex('\n{') + 1:])
    assert payload["benchmarks"][0]["tools"] == ["slow_alias", "fast"]


def _fresh_dir_bench(tmp_path, monkeypatch, mode: str):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    d = tmp_path / ".js" / "etc" / "agents" / "placed"
    d.mkdir(parents=True)
    (d / "01-prompt.md").write_text(
        f"system in %%CURRENT_DIR%%!{{sh echo x >> '{tmp_path}/expansions'}}", encoding="utf-8")
    (d / "01-benchmark.md").write_text("one in %%CURRENT_DIR%% !{sh pwd -P}", encoding="utf-8")
    (d / "02-benchmark.md").write_text("two in %%CURRENT_DIR%% !{sh pwd -P}", encoding="utf-8")
    (tmp_path / ".js" / "jsrc").write_text(
        f"set MODEL deepseek/deepseek-v4-flash\nset BENCH_FRESH_DIR {mode}\n", encoding="utf-8")
    systems: list[str] = []

    def stub(**kwargs):
        systems.append(kwargs["messages"][0].parts[0].text.strip())
        return ModelStreamResult(
            text="ok", tool_calls=[], reasoning="",
            usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1),
            finish_reason="stop", assistant_message=ai.assistant_message("ok"),
        )

    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", stub)
    out = tmp_path / "stats.json"
    rc = _bench("placed", stats_json=str(out))
    rows = json.loads(out.read_text(encoding="utf-8"))["benchmarks"] if out.exists() else []
    counter = tmp_path / "expansions"
    expansions = len(counter.read_text(encoding="utf-8").split()) if counter.exists() else 0
    return rc, work, rows, systems, expansions


def test_bench_works_in_the_run_directory_by_default(tmp_path, monkeypatch):
    rc, work, rows, systems, expansions = _fresh_dir_bench(tmp_path, monkeypatch, "off")
    assert rc == 0
    assert list(work.iterdir()) == []
    assert rows[0]["prompt"] == f"one in {work.resolve()} {work.resolve()}"
    assert expansions == 2
    assert "directory" not in rows[0]


def test_bench_fresh_dir_run_shares_one_new_directory(tmp_path, monkeypatch):
    rc, work, rows, systems, expansions = _fresh_dir_bench(tmp_path, monkeypatch, "run")
    assert rc == 0
    (run_dir,) = work.iterdir()
    assert [row["directory"] for row in rows] == [str(run_dir.resolve())] * 2
    assert rows[0]["prompt"] == f"one in {run_dir.resolve()} {run_dir.resolve()}"
    assert systems == [f"system in {run_dir.resolve()}"] * 2
    assert expansions == 2
    assert Path.cwd() == work.resolve()


def test_bench_fresh_dir_benchmark_gives_each_benchmark_its_own(tmp_path, monkeypatch):
    rc, work, rows, systems, expansions = _fresh_dir_bench(tmp_path, monkeypatch, "benchmark")
    assert rc == 0
    (run_dir,) = work.iterdir()
    one, two = run_dir.resolve() / "01-benchmark", run_dir.resolve() / "02-benchmark"
    assert sorted(p.name for p in run_dir.iterdir()) == ["01-benchmark", "02-benchmark"]
    assert [row["directory"] for row in rows] == [str(one), str(two)]
    assert rows[1]["prompt"] == f"two in {two} {two}"
    assert systems == [f"system in {one}", f"system in {two}"]
    assert expansions == 2
    assert Path.cwd() == work.resolve()


def test_bench_fresh_dir_refuses_an_unknown_value():
    from js import setcmd

    result = setcmd.apply_config_line({}, "set BENCH_FRESH_DIR sometimes")
    assert result.error is not None and not result.changed


def test_a_setup_exchange_without_a_model_call_is_a_saved_setup_row(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    (agent / "01-user.md").write_text("example", encoding="utf-8")
    (agent / "01-agent.md").write_text("example reply", encoding="utf-8")
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))
    out = tmp_path / "stats.json"
    assert _bench("jokertest", stats_json=str(out)) == 0
    setup = json.loads(out.read_text(encoding="utf-8"))["setup"]
    assert setup["calls"] == 0
    chat = session_store.project_folder(tmp_path) / setup["session"]
    assert [m["content"] for m in memory.load_replay_messages(chat / "session.jsonl")] == ["example", "example reply"]


@pytest.mark.parametrize("launch", ["--bench", "--agent"])
def test_benchmark_no_save_keeps_setup_and_cases_in_memory(tmp_path, monkeypatch, launch):
    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    (agent / "01-user.md").write_text("setup")
    calls = []
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub(calls))

    assert cli.main([launch, "jokertest", "--no-save", "-q", "--stats-json", "stats.json"]) == 0

    payload = json.loads((tmp_path / "stats.json").read_text())
    assert len(calls) == 5
    assert payload["setup"]["session"] is None
    assert all(row["session"] is None for row in payload["benchmarks"])
    assert not list(paths.sessions_root().rglob("session.jsonl"))
    assert not list(paths.sessions_root().rglob("bench-*"))
    assert not list(paths.logs_root().rglob("*.log"))


@pytest.mark.parametrize("session_source", ["flag", "env"])
def test_resume_benchmark_chat_runs_only_the_requested_turn(tmp_path, monkeypatch, session_source):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    calls = []
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub(calls))

    assert cli.main(["-a", "jokertest", "-q", "--stats-json", "bench.json"]) == 0
    assert len(calls) == 4
    row = json.loads((tmp_path / "bench.json").read_text())["benchmarks"][0]
    args = ["-a", "jokertest", "-p", "follow up", "-q"]
    if session_source == "env":
        monkeypatch.setenv("JS_SESSION", row["session"])
    else:
        args.extend(("--session", row["session"]))
    assert cli.main(args) == 0

    assert len(calls) == 5
    chat = session_store.project_folder(tmp_path) / row["session"] / "session.jsonl"
    assert [m["content"] for m in memory.load_replay_messages(chat) if m["role"] == "user"] == [
        row["prompt"], "follow up",
    ]


def test_benchmark_prompt_and_tools_use_the_same_chat_workspace(tmp_path, monkeypatch):
    from js.toolkit.core import ToolContext
    from js.toolkit.shell import shell_environment

    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    (agent / "02-prompt.md").write_text("system {{JS_WORK}}")
    (agent / "01-user.md").write_text("setup %%JS_WORK%%")
    (agent / "01-benchmark.md").write_text("case !{sh printenv JS_WORK}")
    for path in agent.glob("0[234]-benchmark.md"):
        path.unlink()
    observed = []

    async def turn(cfg, system, messages, telemetry, **kw):
        context = kw.get("tool_context", ToolContext(cwd=Path.cwd()))
        context.config = cfg
        workspace = shell_environment(context)[1]["JS_WORK"]
        observed.append((system, messages[-1]["content"], workspace, cfg.session_file))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    assert cli.main(["--bench", "jokertest", "-q"]) == 0
    assert len(observed) == 2
    assert observed[0][2] != observed[1][2]
    for (system, prompt, workspace, session), label in zip(observed, ("setup", "case"), strict=True):
        assert system.rstrip().endswith(f"system {workspace}")
        assert prompt == f"{label} {workspace}"
        assert memory.load_system_prompt(session) == system


def test_fresh_cases_write_relative_stats_from_the_run_start(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))

    assert cli.main(["--bench", "jokertest", "-q", "--extra", "BENCH_FRESH_DIR=benchmark",
                     "--stats-json", "stats/results.json", "--stats-csv", "stats/results.csv"]) == 0

    assert (tmp_path / "stats" / "results.json").is_file()
    assert (tmp_path / "stats" / "results.csv").is_file()


def test_fresh_cases_start_without_a_previous_directory_kernel(tmp_path, monkeypatch):
    from js import runtime
    from js.toolkit.core import ToolContext

    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))
    started, stopped = [], []

    class Kernel:
        def __init__(self, cwd):
            self.cwd = cwd

        def shutdown(self):
            stopped.append(self.cwd)

    async def turn(cfg, system, messages, telemetry, **kw):
        context = kw.get("tool_context", runtime.T.STOCK_CONTEXT)
        if context.kernel_session is None:
            started.append(context.cwd)
            context.kernel_session = Kernel(context.cwd)
        assert context.kernel_session.cwd == Path.cwd()

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    assert cli.main(["--bench", "jokertest", "-q", "--extra", "BENCH_FRESH_DIR=benchmark"]) == 0
    assert len(set(started)) == 4
    assert stopped == started


def test_picker_resume_uses_the_fresh_case_directory(tmp_path, monkeypatch):
    import index_entries

    from js import session_picker
    from js.toolkit.core import ToolContext

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))
    agent = _write_agent(tmp_path)
    (agent / "01-benchmark.md").write_text("case !{sh touch case-fixture.txt}")
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))
    assert cli.main(["--bench", "jokertest", "-q", "--extra", "BENCH_FRESH_DIR=benchmark",
                     "--stats-json", "bench.json"]) == 0
    row = json.loads((tmp_path / "bench.json").read_text())["benchmarks"][0]
    session = session_store.project_folder(tmp_path) / row["session"] / "session.jsonl"
    summary = index_entries.by_path()[str(session.resolve())]
    choice = session_picker.Choice(session_picker.RESUME, str(session), cwd=summary["cwd"], agent=summary["agent"])
    monkeypatch.setattr(session_picker, "pick_session", lambda cwd: choice)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)

    def stream(**kwargs):
        assert Path.cwd() == Path(row["directory"])
        assert (cli.runtime.T.STOCK_CONTEXT.cwd / "case-fixture.txt").is_file()
        return _stream_stub([])(**kwargs)

    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", stream)
    assert cli.main(["--session", "-p", "follow up", "-q"]) == 0


def test_saved_benchmark_setup_can_read_previous_exchanges_without_duplicate_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    (agent / "01-user.md").write_text("example")
    (agent / "01-agent.md").write_text("seeded reply")
    (agent / "02-user.md").write_text("!{sh grep -q 'seeded reply' '%%CURRENT_SESSION_FULLPATH%%' "
                                    "&& printf 'saw seed' || printf 'missing seed'}")
    (agent / "03-user.md").write_text("!{sh grep -q 'ok answer' '%%CURRENT_SESSION_FULLPATH%%' "
                                    "&& printf 'saw live reply' || printf 'missing live reply'}")
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub([]))

    assert cli.main(["--bench", "jokertest", "-q", "--stats-json", "bench.json"]) == 0
    row = json.loads((tmp_path / "bench.json").read_text())["setup"]
    session = session_store.project_folder(tmp_path) / row["session"] / "session.jsonl"
    records = [json.loads(line) for line in session.read_text().splitlines()]
    assert [entry["message"]["content"] for entry in records if entry["kind"] == "message"] == [
        "example", "seeded reply", "saw seed", "ok answer", "saw live reply", "ok answer",
    ]


@pytest.mark.parametrize("flags", [[], ["--no-save"]])
def test_explicit_bench_ignores_stale_inherited_session(tmp_path, monkeypatch, flags):
    monkeypatch.chdir(tmp_path)
    _write_agent(tmp_path)
    missing = tmp_path / "missing" / "session.jsonl"
    monkeypatch.setenv("JS_SESSION", str(missing))
    calls = []
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub(calls))

    assert cli.main(["--bench", "jokertest", "-q", *flags]) == 0
    assert len(calls) == 4
    assert not missing.exists()


def test_bench_system_prompt_leaves_out_instruction_files(tmp_path, monkeypatch):
    """JS.md and AGENTS.md steer an agent's normal runs; a benchmark measures
    the agent's own prompt files only."""
    from js import config

    monkeypatch.chdir(tmp_path)
    agent = _write_agent(tmp_path)
    for path in agent.glob("0[234]-benchmark.md"):
        path.unlink()
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text("PROJECT RULE: park scripts in ~/scripts", encoding="utf-8")
    (paths.home() / "JS.md").write_text("HOME RULE: talk like an ape", encoding="utf-8")
    found = config.from_env(save_session=False, inherit_session=False, agent_id="jokertest").agents_files
    assert {p.name for p in found} >= {"AGENTS.md", "JS.md"}, found
    systems = []

    async def turn(cfg, system, messages, telemetry, **kw):
        systems.append(system)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    assert cli.main(["--bench", "jokertest", "-q"]) == 0
    assert len(systems) == 1
    assert "You answer tersely." in systems[0]
    assert "PROJECT RULE" not in systems[0]
    assert "HOME RULE" not in systems[0]


def test_a_body_ending_in_halt_is_not_sent_and_the_next_case_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    d = tmp_path / ".js" / "etc" / "agents" / "halter"
    d.mkdir(parents=True)
    (d / "01-benchmark.md").write_text('Needs a jail.\n\n!{sh echo "%%HALT%%"}\n', encoding="utf-8")
    (d / "02-benchmark.md").write_text("Runs anyway.", encoding="utf-8")
    captured: list = []
    monkeypatch.setattr(cli.runtime.model_client, "stream_model_async", _stream_stub(captured))

    out = tmp_path / "stats.json"
    rc = _bench("halter", stats_json=str(out))

    rows = {r["name"]: r for r in json.loads(out.read_text(encoding="utf-8"))["benchmarks"]}
    assert len(captured) == 1
    assert rows["01-benchmark"]["ok"] is False and "HALT" in rows["01-benchmark"]["error"]
    assert rows["01-benchmark"]["calls"] == 0
    assert rows["02-benchmark"]["ok"] is True
    assert rc == 1
