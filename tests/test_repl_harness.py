from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import ai
import pytest
from repl_driver import record_turns, repl_state, run_async, turn_stub, within

from js import (
    cache_keepalive,
    cli,
    events,
    logins,
    model_client,
    model_metadata,
    paths,
    picker,
    repl,
    runtime,
    settings,
)
from js.config import Config
from js.memory import append_message, load_messages
from js.repl_state import ReplState
from js.toolkit import ToolContext


def _debug_records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def make_cfg(tmp_path: Path) -> Config:
    return Config(
        agent_id="repl-agent",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "repl-agent",
        model="offline-test-model",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_tool_iterations=5,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".js" / "var" / "sessions" / "repl-agent" / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "repl-agent",
        session_file=tmp_path / ".js" / "var" / "sessions" / "repl-agent" / "repl" / "session.jsonl",
        prompts_dir=tmp_path / "prompts" / "repl-agent",
    )


def repl_cfg(tmp_path: Path, monkeypatch, **fields) -> Config:
    """make_cfg with ``fields`` replaced and the agent's prompt in place, the
    working directory the test's own."""
    monkeypatch.chdir(tmp_path)
    cfg = replace(make_cfg(tmp_path), **fields)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    return cfg


def _route(turn) -> tuple:
    return turn.cfg.provider_id, turn.cfg.provider_base_url, turn.cfg.provider_api_key


def test_reset_command_is_durable_for_later_session_load(tmp_path, monkeypatch):
    cfg = repl_cfg(tmp_path, monkeypatch)
    append_message(cfg.session_file, {"role": "user", "content": "old"})
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/reset", "new"], wait=True)

    [turn] = turns
    assert [message["content"] for message in turn.messages] == ["new"]
    assert load_messages(cfg.session_file) == turn.messages


def test_refresh_model_catalog_command_forces_refresh(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch)
    seen: list[str] = []

    def refresh_stub() -> bool:
        seen.append("forced")
        print("refreshed")
        return True

    monkeypatch.setattr(model_metadata, "force_refresh_model_catalog", refresh_stub)
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/refresh-model-catalog"])

    assert turns == []
    assert seen == ["forced"]


def _other_sessions(cfg) -> list:
    return sorted(path for path in cfg.session_file.parent.parent.glob("*/session.jsonl") if path != cfg.session_file)


def test_wipe_leaves_the_chat_and_continues_in_a_new_one(tmp_path, monkeypatch):
    cfg = repl_cfg(tmp_path, monkeypatch)
    append_message(cfg.session_file, {"role": "user", "content": "old"})
    turns = record_turns(monkeypatch)

    state = run_async(monkeypatch, cfg, ["/wipe", "new"])

    # The REPL ends to start again in the new chat; nothing ran here after it.
    assert turns == []
    assert load_messages(cfg.session_file) == [{"role": "user", "content": "old"}]
    [fresh] = _other_sessions(cfg)
    assert state.switch_session.path == fresh
    assert load_messages(fresh) == []

def test_unknown_commands_that_share_prefixes_are_refused_not_swallowed(tmp_path, monkeypatch):
    cfg = repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/setty MODEL nope", "/showtime", "/compact-autoload", "hello"],
              wait=True, live_settings=settings.seed_defaults())

    [turn] = turns
    assert turn.messages[-1]["content"] == "hello"
    assert turn.cfg.model == cfg.model


def test_repl_runtime_exception_rolls_back_persisted_user_message(monkeypatch, tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    append_message(cfg.session_file, {"role": "user", "content": "existing"})

    def run_turn_stub(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["cause failure", "exit"], wait=True)

    captured = capsys.readouterr()
    assert "RuntimeError: boom" in captured.out
    assert load_messages(cfg.session_file) == [{"role": "user", "content": "existing"}]


def test_repl_cancelled_turn_emits_cancel_event(monkeypatch, tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    append_message(cfg.session_file, {"role": "user", "content": "existing"})
    seen: list[tuple[str, dict]] = []

    class RecordingHooks(events.EventHooks):
        def emit(self, event: str, **payload):
            seen.append((event, payload))
            return super().emit(event, **payload)

    def run_turn_stub(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(events, "EventHooks", RecordingHooks)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["interrupt me", "exit"], wait=True)

    assert ("input", {"text": "interrupt me", "attachments": []}) in seen
    assert ("cancel", {"reason": "cancelled"}) in seen
    assert load_messages(cfg.session_file) == [{"role": "user", "content": "existing"}]


def test_idle_keepalive_does_not_resend_a_discarded_turn(monkeypatch, tmp_path):
    cfg = repl_cfg(tmp_path, monkeypatch, model="claude-opus-5-5", provider_id="cliproxyapi",
                   provider_base_url="http://localhost:8999/v1", max_output_tokens=1000)
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", context)
    state, prompt_spec = repl_state(cfg, live_settings=settings.seed_defaults())
    user = {"role": "user", "content": "discard this prompt"}
    state.messages.append(user)
    append_message(cfg.session_file, user)
    started = asyncio.Event()
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        started.set()
        if kwargs["max_output_tokens"] != 1:
            await asyncio.Future()
        raise RuntimeError("unexpected refresh")

    monkeypatch.setattr(model_client, "stream_model_async", stream)

    async def cancel_then_idle():
        loop = asyncio.get_running_loop()
        turn = loop.create_task(repl._do_turn(cfg, state, runtime.Telemetry(None), prompt_spec, user, cfg, loop))
        await within(started.wait(), "the provider request to start")
        request = context.cached_request
        assert request is not None
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert state.messages == load_messages(cfg.session_file) == []

        keepalive = cache_keepalive.CacheKeepalive(
            context=context, live=lambda: state.settings, busy=lambda: False,
            route=lambda: (request.model, request.provider_id, request.base_url, request.api_key, request.headers or {}),
            compact=lambda: pytest.fail("compaction before the idle deadline"),
            clock=lambda: request.sent_at + 270,
        )
        await keepalive.step()

    asyncio.run(cancel_then_idle())
    assert len(calls) == 1


def test_repl_input_hook_error_records_debug_telemetry(monkeypatch, tmp_path):
    debug_log = tmp_path / "debug.log"
    cfg = replace(make_cfg(tmp_path), debug_log=debug_log)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")

    def run_turn_stub(*args, **kwargs):
        return None

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input echo nope", "hello", "exit"], wait=True)

    records = _debug_records(debug_log)
    assert {
        "kind": "event_handler_error",
        "event": "input",
        "handler": "echo nope",
        "error": "unsupported event handler command: echo",
    }.items() <= records[0].items()


def test_repl_set_runtime_debug_enables_later_event_telemetry(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    debug_log = cfg.session_file.parent / paths.EVENTS_LOG
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")

    def run_turn_stub(*args, **kwargs):
        return None

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set DEBUG_LOG on", "/on input echo nope", "hello", "exit"], wait=True)

    records = _debug_records(debug_log)
    assert {
        "kind": "event_handler_error",
        "event": "input",
        "handler": "echo nope",
        "error": "unsupported event handler command: echo",
    }.items() <= records[0].items()


def test_repl_cancel_hook_error_records_debug_telemetry(monkeypatch, tmp_path):
    debug_log = tmp_path / "debug.log"
    cfg = replace(make_cfg(tmp_path), debug_log=debug_log)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")

    def run_turn_stub(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on cancel echo nope", "interrupt me", "exit"], wait=True)

    records = _debug_records(debug_log)
    assert {
        "kind": "event_handler_error",
        "event": "cancel",
        "handler": "echo nope",
        "error": "unsupported event handler command: echo",
    }.items() <= records[0].items()


def test_repl_cancel_hook_partial_load_sampling_change_updates_next_turn(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), project_dir=tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (tmp_path / "cancel.irc").write_text("set TEMPERATURE 0.2\nbogus nope\n", encoding="utf-8")
    calls = 0
    temperatures: list[float | None] = []

    def run_turn_stub(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError
        temperatures.append(kwargs["sampling"].temperature)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on cancel load cancel.irc", "interrupt me", "hello", "exit"], wait=True)

    assert temperatures == [0.2]


def test_repl_input_hook_dispatches_before_run_turn(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    trace_overrides: list[bool] = []

    def run_turn_stub(*args, **kwargs):
        trace_overrides.append(kwargs["trace_override"])

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input set TRACE on", "hello", "exit"], wait=True)

    assert trace_overrides == [True]


def test_repl_input_hook_does_not_drop_existing_sampling_override(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), layer_flag={"TEMPERATURE": 0.9})
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    temperatures: list[float | None] = []

    def run_turn_stub(*args, **kwargs):
        temperatures.append(kwargs["sampling"].temperature)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input set COMPACTION_AUTO off", "hello", "exit"], wait=True)

    assert temperatures == [0.9]


def test_repl_input_hook_sampling_change_updates_turn_sampling(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), layer_flag={"TEMPERATURE": 0.9})
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    temperatures: list[float | None] = []

    def run_turn_stub(*args, **kwargs):
        temperatures.append(kwargs["sampling"].temperature)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input set TEMPERATURE 0.2", "hello", "exit"], wait=True)

    assert temperatures == [0.2]


def test_repl_input_hook_partial_load_model_change_updates_turn_model(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), project_dir=tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (tmp_path / "model.irc").write_text("set MODEL hook-model\nbogus nope\n", encoding="utf-8")
    models: list[str] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        models.append(cfg_arg.model)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input load model.irc", "hello", "exit"], wait=True)

    assert models == ["hook-model"]


def test_repl_input_hook_partial_load_provider_change_updates_turn_config(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), project_dir=tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (tmp_path / "provider.irc").write_text(
        "set PROVIDER openai\n"
        "set BASE_URL http://provider.test/v1\n"
        "set API_KEY sk-hook\n"
        "bogus nope\n",
        encoding="utf-8",
    )
    seen: list[tuple[str | None, str | None, str | None]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        seen.append((cfg_arg.provider_id, cfg_arg.provider_base_url, cfg_arg.provider_api_key))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input load provider.irc", "hello", "exit"], wait=True)

    assert seen == [("openai", "http://provider.test/v1", "sk-hook")]


def test_repl_input_hook_partial_load_tool_aliases_update_turn_config(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), project_dir=tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (tmp_path / "tools.irc").write_text(
        'set TOOL_ALIASES [{"match":["offline-test-model"],"aliases":{"read":"r"}}]\n'
        "bogus nope\n",
        encoding="utf-8",
    )
    seen: list[list[dict]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        seen.append(cfg_arg.settings.get("TOOL_ALIASES", []))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on input load tools.irc", "hello", "exit"], wait=True)

    assert seen == [[{"match": ["offline-test-model"], "aliases": {"read": "r"}}]]


def test_repl_set_limit_updates_turn_config(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    max_tool_result_bytes: list[int] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        max_tool_result_bytes.append(cfg_arg.max_tool_result_bytes)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set TOOL_RESULT_MAX 123", "hello", "exit"], wait=True)

    assert max_tool_result_bytes == [123]


def test_repl_set_subagent_prefer_inherit_updates_turn_config(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    prefer_inherit: list[bool] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        prefer_inherit.append(cfg_arg.prefer_inherit)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set SUBAGENT_INHERIT_MODEL on", "hello", "exit"], wait=True)

    assert prefer_inherit == [True]


def test_repl_set_subagent_lock_model_updates_turn_config_and_task_schema(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "agent.yaml").write_text("tools: [task:lazy]\n", encoding="utf-8")
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    seen: list[tuple[bool, bool]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        task_tool = kwargs["tool_registry"].resolve("task")
        assert task_tool is not None
        params = task_tool.openai_spec()["function"]["parameters"]["properties"]
        seen.append((cfg_arg.lock_subagent_model, "model" in params))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set SUBAGENT_MODEL_LOCK on", "hello", "exit"], wait=True)

    assert seen == [(True, False)]


def test_repl_set_max_output_updates_turn_config(monkeypatch, tmp_path):
    # There is no magic value that forces a nullable int knob to None
    # regardless of its baseline. `set -key` clears a *live session override* back to whatever the knob's baseline
    # already was (here: cfg's own None default, since nothing else set it).
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    max_output_tokens: list[int | None] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        max_output_tokens.append(cfg_arg.max_output_tokens)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, [
                "/set OUTPUT_TOKENS_MAX 5000",
                "hello",
                "/set -OUTPUT_TOKENS_MAX",
                "hello",
                "exit",
            ], wait=True)

    assert max_output_tokens == [5000, None]


def test_repl_set_reasoning_effort_updates_turn_config(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    reasoning_efforts: list[str | None] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        reasoning_efforts.append(cfg_arg.reasoning_effort)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set EFFORT max", "hello", "exit"], wait=True)

    # `max` is a real ladder stop (reasoning.py); reasoning.snap_effort floors
    # it per model.
    assert reasoning_efforts == ["max"]


def test_repl_preserves_provider_default_reasoning_effort(monkeypatch, tmp_path):
    live = settings.seed_defaults()
    settings.set_dotted(live, ("EFFORT",), None)
    cfg = replace(make_cfg(tmp_path), reasoning_effort="xhigh", settings=live)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    seen: list[tuple[str | None, str | None]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        seen.append((cfg_arg.reasoning_effort, kwargs["reasoning_effort_override"]))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["hello", "exit"], wait=True)

    assert seen == [("xhigh", "xhigh")]


def test_repl_set_reasoning_effort_off_disables_provider_default(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), reasoning_effort="xhigh", settings=settings.seed_defaults())
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    seen: list[tuple[str | None, str | None]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        seen.append((cfg_arg.reasoning_effort, kwargs["reasoning_effort_override"]))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set EFFORT off", "hello", "exit"], wait=True)

    assert seen == [("off", "off")]


def test_repl_set_reasoning_effort_clear_via_dash_key_restores_the_default(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), reasoning_effort="xhigh", settings=settings.seed_defaults())
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    seen: list[tuple[str | None, str | None]] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        seen.append((cfg_arg.reasoning_effort, kwargs["reasoning_effort_override"]))

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, [
                "/set EFFORT off",
                "/set -EFFORT",
                "hello",
                "exit",
            ], wait=True)

    default = settings.default_value("EFFORT")
    assert seen == [(default, default)]


def test_repl_set_runtime_trace_updates_turn_config(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), trace=False)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    traces: list[bool] = []

    def run_turn_stub(cfg_arg, *args, **kwargs):
        traces.append(cfg_arg.trace)

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/set TRACE on", "hello", "exit"], wait=True)

    assert traces == [True]


def test_repl_set_provider_extra_reaches_model_params(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    params_seen: list[dict | None] = []

    class FakeProvider:
        async def aclose(self):
            return None

    class FakeModel:
        provider = FakeProvider()

    async def stream_async_stub(*, model, messages, tools, params, on_text):
        params_seen.append(params)
        return cli.runtime.model_client.ModelStreamResult(
            text="ok",
            tool_calls=[],
            reasoning="",
            usage=None,
            finish_reason="stop",
            assistant_message=ai.assistant_message("ok"),
        )

    monkeypatch.setattr(cli.model_metadata, "resolve_max_output", lambda _model, _provider_id: None)
    monkeypatch.setattr(cli.runtime.model_client, "resolve_model", lambda *args, **kwargs: FakeModel())
    monkeypatch.setattr(cli.runtime.model_client, "_stream_async", stream_async_stub)

    run_async(monkeypatch, cfg, [
                '/set EXTRA_PARAMS {"extra_body":{"live_flag":true}}',
                "hello",
                "exit",
            ], wait=True)

    assert len(params_seen) == 1
    assert params_seen[0] is not None
    assert params_seen[0].extra_body == {"live_flag": True}


def test_repl_turn_end_hook_partial_load_sampling_change_updates_next_turn(monkeypatch, tmp_path):
    cfg = replace(make_cfg(tmp_path), project_dir=tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    (tmp_path / "turn-end.irc").write_text("set TEMPERATURE 0.2\nbogus nope\n", encoding="utf-8")
    calls = 0
    temperatures: list[float | None] = []

    def run_turn_stub(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            kwargs["event_hooks"].emit("turn_end", reason="stop")
            return None
        temperatures.append(kwargs["sampling"].temperature)
        return None

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/on turn_end load turn-end.irc", "first", "second", "exit"], wait=True)

    assert temperatures == [0.2]


def test_provider_commands_mutate_runtime_state(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, [
        "/provider openai", "/baseurl http://localhost:11434/v1", "/apikey ollama", "hello",
    ], wait=True)

    [turn] = turns
    assert _route(turn) == ("openai", "http://localhost:11434/v1", "ollama")


def test_first_class_provider_shortcuts_use_defaults(tmp_path, capsys, monkeypatch):
    # /provider <name> must resolve provider DEFAULTS — isolate from the operator's
    # real saved logins + provider env overrides, or a saved ollama login (e.g. a
    # Tailscale URL) leaks in and the test snaps on the real box.
    for var in (
        "OLLAMA_BASE_URL", "OLLAMA_LOCAL_BASE_URL", "OLLAMA_API_KEY", "OLLAMA_LOCAL_API_KEY",
        "LLAMACPP_BASE_URL", "LLAMA_CPP_BASE_URL", "LLAMACPP_API_KEY", "LLAMA_CPP_API_KEY",
        "XIAOMI_TP_BASE_URL", "MIMO_TP_BASE_URL", "XIAOMI_TP_KEY", "MIMO_TP_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(logins, "load_logins", lambda *a, **k: {})

    cfg = repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, [
        "/provider ollama", "one", "/provider llama.cpp", "two", "/provider mimo-token-plan", "three",
    ], wait=True)

    ollama, llama_cpp, mimo = turns
    assert _route(ollama) == ("ollama", "http://127.0.0.1:11434/v1", "ollama")
    assert _route(llama_cpp) == ("llama.cpp", "http://127.0.0.1:8080/v1", "x")
    assert _route(mimo)[:2] == ("mimo-token-plan", "https://token-plan-sgp.xiaomimimo.com/v1")
    out = capsys.readouterr().out
    assert "ollama" in out
    assert "llama.cpp" in out
    assert "mimo-token-plan" in out


def test_login_loads_saved_provider_bundle(tmp_path, monkeypatch):
    from js import logins

    cfg = repl_cfg(tmp_path, monkeypatch)
    logins.set_config_dir(tmp_path / "login-store")
    logins.save_login(
        logins.Login(
            provider_id="openai",
            sdk_provider_id="openai",
            provider_base_url="http://localhost:11434/v1",
            provider_api_key="ollama",
        )
    )
    turns = record_turns(monkeypatch)

    try:
        run_async(monkeypatch, cfg, ["/login openai", "hello"], wait=True)
    finally:
        logins.set_config_dir(None)

    [turn] = turns
    assert _route(turn) == ("openai", "http://localhost:11434/v1", "ollama")


def test_logout_clears_provider_state(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="openai",
                   provider_base_url="http://localhost:11434/v1", provider_api_key="ollama")
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/logout", "hello"], wait=True)

    [turn] = turns
    assert _route(turn) == (None, None, None)


def test_models_command_lists_provider_models(monkeypatch, tmp_path, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="openai",
                   provider_base_url="http://localhost:11434/v1", provider_api_key="ollama")
    turns = record_turns(monkeypatch)

    async def fake_list_models():
        return ["model-a", "model-b", "model-c"]

    class FakeProvider:
        async def list_models(self):
            return await fake_list_models()

    monkeypatch.setattr(ai, "get_provider", lambda *args, **kwargs: FakeProvider())

    run_async(monkeypatch, cfg, ["/models 2"])

    assert turns == []
    out = capsys.readouterr().out
    assert "model-a" in out
    assert "model-b" in out
    assert "model-c" not in out


def test_models_command_refuses_without_provider(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(logins, "models_for_provider", lambda *a: pytest.fail("listed models without a provider"))
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/models"])

    assert turns == []
    assert capsys.readouterr().out


def test_provider_command_shows_current_value_when_bare(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="openai")
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/provider"])

    assert turns == []
    assert "openai" in capsys.readouterr().out


def test_model_command_opens_picker_and_updates_state(monkeypatch, tmp_path, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch)
    config_path = tmp_path / "config" / "jsrc"
    monkeypatch.setattr(paths, "global_config_file", lambda: config_path)
    turns = record_turns(monkeypatch)

    monkeypatch.setattr(
        picker,
        "pick_model",
        lambda **kwargs: {
            "provider_id": "deepseek",
            "provider_base_url": None,
            "provider_api_key": "sk-test",
            "provider_headers": {},
            "model": "deepseek-v4-flash",
        },
    )

    run_async(monkeypatch, cfg, ["/model", "hello"], wait=True)

    [turn] = turns
    assert turn.cfg.provider_id == "deepseek"
    assert turn.cfg.provider_api_key == "sk-test"
    assert turn.cfg.model == "deepseek-v4-flash"
    assert not config_path.exists()


def test_a_picked_model_reaches_the_jsrc_only_through_save(monkeypatch, tmp_path, capsys):
    from js import logins

    # The real picker offers logged-in providers. Its stub must establish the
    # same prerequisite so restart resolves the saved prefix without relying
    # on the invoking user's credentials.
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "login-store")
    logins.save_login(logins.Login(
        provider_id="openai",
        provider_base_url="https://api.openai.com/v1",
        provider_api_key="sk-test",
    ))
    cfg = repl_cfg(tmp_path, monkeypatch)
    config_path = tmp_path / "config" / "jsrc"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("set MODEL deepseek/deepseek-v4-flash\n", encoding="utf-8")
    monkeypatch.setattr(paths, "global_config_file", lambda: config_path)
    turns = record_turns(monkeypatch)
    jsrc_after_pick: list[str] = []

    async def typing(enter):
        await enter("/model")
        jsrc_after_pick.append(config_path.read_text(encoding="utf-8"))
        await enter("/save")
        await enter("hello")

    monkeypatch.setattr(
        picker,
        "pick_model",
        lambda **kwargs: {
            "provider_id": "openai",
            "provider_base_url": "https://api.openai.com/v1",
            "provider_api_key": "sk-test",
            "provider_headers": {},
            "model": "gpt-5.5",
        },
    )

    run_async(monkeypatch, cfg, typing, live_settings=settings.seed_defaults())

    [turn] = turns
    assert turn.cfg.provider_id == "openai"
    assert turn.cfg.provider_base_url == "https://api.openai.com/v1"
    assert turn.cfg.model == "gpt-5.5"
    assert jsrc_after_pick == ["set MODEL deepseek/deepseek-v4-flash\n"]
    assert config_path.read_text(encoding="utf-8") == "set MODEL openai/gpt-5.5\n"

    from js.config import InvocationSources, from_env

    boot_cfg = from_env(save_session=False, cwd=tmp_path, sources=InvocationSources(ignore_local_config=True))
    assert boot_cfg.provider_id == "openai"
    assert boot_cfg.model == "gpt-5.5"


def test_model_command_with_prefixed_provider_resets_provider_state(tmp_path, monkeypatch):
    from js import logins

    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="deepseek", provider_base_url="https://api.deepseek.com",
                   provider_api_key="sk-deepseek", provider_headers={"x-deepseek": "1"})
    logins.set_config_dir(tmp_path / "login-store")
    logins.save_login(
        logins.Login(
            provider_id="ollama",
            provider_base_url="http://ollama.test/v1",
            provider_api_key="ollama",
        )
    )
    turns = record_turns(monkeypatch)
    try:
        run_async(monkeypatch, cfg, ["/model ollama/gemma4:e2b", "hello"], wait=True)
    finally:
        logins.set_config_dir(None)

    [turn] = turns
    assert _route(turn) == ("ollama", "http://ollama.test/v1", "ollama")
    assert turn.cfg.provider_headers == {}
    assert turn.cfg.model == "gemma4:e2b"


def test_model_command_unlogged_vendor_prefix_stays_on_pinned_endpoint(tmp_path, monkeypatch):
    """`/model vendor/model` switches directly only when that vendor is
    a saved login. With no login and a pinned gateway, the REPL agrees with the
    router — the endpoint holds and the whole id rides it (no hijack)."""
    from js import logins

    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="omp", provider_base_url="https://gateway.test/v1",
                   provider_api_key="sk-omp", provider_headers={"x-omp": "1"})
    logins.set_config_dir(tmp_path / "login-store")  # empty store: no anthropic login
    turns = record_turns(monkeypatch)
    try:
        run_async(monkeypatch, cfg, ["/model anthropic/claude-sonnet-4", "hello"], wait=True)
    finally:
        logins.set_config_dir(None)

    [turn] = turns
    # Endpoint unchanged; the full prefixed id is passed through verbatim.
    assert _route(turn) == ("omp", "https://gateway.test/v1", "sk-omp")
    assert turn.cfg.provider_headers == {"x-omp": "1"}
    assert turn.cfg.model == "anthropic/claude-sonnet-4"


def test_model_command_unlogged_vendor_prefix_stays_bare_without_pinned_endpoint(tmp_path, monkeypatch):
    """Even with no pinned provider, a vendor prefix is only an
    endpoint switch when that vendor is a saved login; otherwise it is a plain
    model id."""
    from js import logins

    cfg = repl_cfg(tmp_path, monkeypatch)
    logins.set_config_dir(tmp_path / "login-store")
    turns = record_turns(monkeypatch)
    try:
        run_async(monkeypatch, cfg, ["/model anthropic/claude-sonnet-4", "hello"], wait=True)
    finally:
        logins.set_config_dir(None)

    [turn] = turns
    assert _route(turn) == (None, None, None)
    assert turn.cfg.provider_headers == {}
    assert turn.cfg.model == "anthropic/claude-sonnet-4"


def test_provider_command_uses_saved_login(tmp_path, monkeypatch):
    from js import logins

    cfg = repl_cfg(tmp_path, monkeypatch)
    logins.set_config_dir(tmp_path / "login-store")
    logins.save_login(
        logins.Login(
            provider_id="my-proxy",
            sdk_provider_id="openai",
            provider_base_url="http://proxy.test/v1",
            provider_api_key="sk-proxy",
        )
    )
    turns = record_turns(monkeypatch)
    try:
        run_async(monkeypatch, cfg, ["/provider my-proxy", "hello"], wait=True)
    finally:
        logins.set_config_dir(None)

    [turn] = turns
    assert _route(turn) == ("my-proxy", "http://proxy.test/v1", "sk-proxy")


def test_picker_open_preserves_explicit_logout_over_config(monkeypatch, tmp_path):
    cfg = repl_cfg(tmp_path, monkeypatch, provider_id="openai", provider_base_url="http://cfg.test/v1",
                   provider_api_key="cfg-key")
    captured = {}

    def fake_pick_model(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(picker, "pick_model", fake_pick_model)

    run_async(monkeypatch, cfg, ["/logout", "/model"])

    assert captured["provider_id"] is None
    assert captured["provider_base_url"] is None
    assert captured["provider_api_key"] is None

def test_config_for_turn_carries_provider_overrides(tmp_path):
    cfg = make_cfg(tmp_path)
    state = ReplState(
        model="other-model",
        provider_id=None,
        provider_base_url="http://proxy.test/v1",
        provider_api_key="sk-proxy",
    )

    active = state.config_for_turn(cfg)
    assert active.model == "other-model"
    assert active.provider_id is None
    assert active.provider_base_url == "http://proxy.test/v1"
    assert active.provider_api_key == "sk-proxy"


def test_config_for_turn_keeps_pinned_provider_for_prefixed_model(tmp_path):
    # A gateway/openrouter model id like "anthropic/claude-..." selected under an
    # explicitly pinned provider must NOT let the prefix hijack the provider or
    # inherit the gateway's base/api/headers onto a native provider transport.
    cfg = make_cfg(tmp_path)
    state = ReplState(
        model="anthropic/claude-sonnet-4",
        provider_id="omp",
        provider_base_url="https://gateway.test/v1",
        provider_api_key="sk-omp",
        provider_headers={"x-omp": "1"},
    )

    active = state.config_for_turn(cfg)
    assert active.provider_id == "omp"
    assert active.model == "anthropic/claude-sonnet-4"
    assert active.provider_base_url == "https://gateway.test/v1"
    assert active.provider_api_key == "sk-omp"
    assert active.provider_headers == {"x-omp": "1"}


def test_config_for_turn_strips_same_provider_prefix(tmp_path):
    # When the prefix names the pinned provider, the prefix is stripped without
    # disturbing the pinned credentials.
    cfg = make_cfg(tmp_path)
    state = ReplState(
        model="deepseek/deepseek-v4-flash",
        provider_id="deepseek",
        provider_base_url="https://api.deepseek.com",
        provider_api_key="sk-deepseek",
    )

    active = state.config_for_turn(cfg)
    assert active.provider_id == "deepseek"
    assert active.model == "deepseek-v4-flash"
    assert active.provider_base_url == "https://api.deepseek.com"
    assert active.provider_api_key == "sk-deepseek"


def test_config_for_turn_routes_prefix_when_provider_unset(monkeypatch, tmp_path):
    # With no explicit provider, a `provider/model` prefix routes ONLY when the
    # operator logged into that provider (an env key never creates a route).
    from js import logins

    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="x"))
    cfg = make_cfg(tmp_path)
    state = ReplState(
        model="deepseek/deepseek-v4-flash",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
    )

    active = state.config_for_turn(cfg)
    assert active.provider_id == "deepseek"
    assert active.model == "deepseek-v4-flash"


def test_repl_skill_command_sends_user_only_skill_and_rejects_unknown(monkeypatch, tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (cfg.prompts_dir / "00-system.md").write_text("SYSTEM\n", encoding="utf-8")
    skill = tmp_path / ".js" / "lib" / "skills" / "secret" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\ndisable-model-invocation: true\n---\nuser-only body\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    turns: list[str] = []

    def run_turn_stub(cfg, system, messages, *args, **kwargs):
        turns.append(messages[-1]["content"])

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, ["/skill nosuch", "/skill secret check the plan", "exit"], wait=True)

    assert len(turns) == 1
    assert "user-only body" in str(turns[0])
    assert "check the plan" in str(turns[0])


def test_bare_skill_command_lists_builtin_skills_without_a_turn(tmp_path, monkeypatch, capsys):
    cfg = repl_cfg(tmp_path, monkeypatch)
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/skill"])

    out = capsys.readouterr().out
    assert turns == []
    for name in ("js-tools", "js-runtime-loop", "js-repo-orientation"):
        assert name in out
