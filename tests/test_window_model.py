"""A split REPL picks and uses a separate model in each chat, offline."""

import asyncio

import pytest
from repl_driver import run_async, settled
from test_runtime_offline_integration import model_text_result
from test_subagent_windows import _text, _until, _worker

from js import (
    logins,
    memory,
    messages as msgs,
    model_client,
    model_metadata,
    picker,
    runtime,
    session_catalog,
    settings,
    supervisor,
)
from js.config import from_env
from js.toolkit import subagents


@pytest.mark.parametrize("first", ["/model second/model-b", "/window model second/model-b",
                                   "/window 2 model second/model-b", "/model"])
def test_window_model_routes_the_first_and_subsequent_turns(monkeypatch, tmp_path, first):
    monkeypatch.chdir(tmp_path)
    for provider in ("first", "second", "third"):
        logins.save_login(logins.Login(provider, "openai", provider_base_url=f"http://{provider}.invalid/v1",
                                       provider_api_key=f"key-{provider}", provider_headers={"test": provider}))
    monkeypatch.setenv("JS_MODEL", "first/model-a")
    _worker(tmp_path)
    (tmp_path / ".js/etc/agents/subagents/worker/agent.yaml").write_text(
        "tools: []\nmodel: worker-default\n", encoding="utf-8")
    cfg = from_env(save_session=True)
    screen_parts, calls, picks = {}, [], []

    async def stream(*, provider_id, model_id, provider_base_url, provider_api_key, provider_headers, on_text, **kw):
        calls.append((provider_id, model_id, provider_base_url, provider_api_key, provider_headers.get("test")))
        on_text("answer")
        return model_text_result("answer")

    def pick(**selection):
        picks.append(selection)
        return {"provider_id": "second", "model": "model-b", "provider_base_url": "http://second.invalid/v1",
                "provider_api_key": "key-second", "provider_headers": {"test": "second"}}

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    monkeypatch.setattr(picker, "pick_model", pick)

    async def script(enter):
        windows = screen_parts["windows"]
        status = screen_parts["status"]
        await enter("main first")
        await _until(lambda: len(calls) == 1 and not supervisor.get_current().turn_active())
        await enter("/window new agent subagents/worker name child")
        child = windows.view().owner
        assert child.number == 2 and windows.visible == [1, 2]
        await enter("/window model")
        await settled()
        assert "first/worker-default" in _text(child.scrollback)
        if first.startswith("/window 2"):
            await enter("/window 1")
        await enter(first)
        await settled()
        confirmation = _text(child.scrollback)
        fresh_status = status(120)
        await enter("child first")
        await _until(child.ended_here)
        assert calls[-1][:2] == ("second", "model-b")
        assert "second/model-b" in confirmation
        assert "second/model-b" in fresh_status
        assert session_catalog.last_stamp(cfg.session_file)["model"] == "model-a"
        path = child.context.config.session_file
        assert memory.last_reply_stamp(path)["model"] == "model-b"

        await enter("/window new agent subagents/worker name sibling")
        sibling = windows.view().owner
        await enter("sibling first")
        await _until(sibling.ended_here)
        sibling_path = sibling.context.config.session_file
        sibling_before, main_before = sibling_path.read_bytes(), cfg.session_file.read_bytes()
        await enter("/window child")
        await enter("/model third/model-c")
        await settled()
        confirmation = _text(child.scrollback)
        assert "third/model-c" in confirmation
        await enter("/window model")
        await settled()
        assert _text(child.scrollback).count("third/model-c") > confirmation.count("third/model-c")
        assert "third/model-c" in status(120)
        switch = session_catalog.last_stamp(path)
        assert (switch["provider"], switch["model"]) == ("third", "model-c")
        assert memory.last_reply_stamp(path)["model"] == "model-b"
        assert cfg.session_file.read_bytes() == main_before
        await enter("child follow-up")
        await _until(child.ended_here)
        assert memory.last_reply_stamp(path)["provider"] == "third"
        assert memory.last_reply_stamp(path)["model"] == "model-c"
        assert sibling_path.read_bytes() == sibling_before
        assert session_catalog.last_stamp(cfg.session_file)["model"] == "model-a"
        await enter("/window 1")
        assert "first/model-a" in status(120)
        await enter("main follow-up")
        await _until(lambda: len(calls) == 5 and not supervisor.get_current().turn_active())
        assert memory.last_reply_stamp(cfg.session_file)["model"] == "model-a"
        assert [msg["content"] for msg in memory.load_replay_messages(path) if msg["role"] == "user"] == [
            "child first", "child follow-up"]

        await enter("/window 2")
        await enter("/set MODEL main-default")
        await settled()
        notice = _text(child.scrollback)
        assert msgs.MODEL_SETTING_SCOPE.text(number=1, model="first/main-default") in notice
        assert "third/model-c" in status(120)
        await enter("child after shared set")
        await _until(child.ended_here)
        await enter("/window 1 model")
        await settled()
        said = msgs.WINDOW_MODEL.text(number=1, selection=msgs.MODEL_SET.words(model="first/main-default"))
        assert said in _text(windows.view().scrollback) and "first/main-default" in status(120)
        await enter("main after shared set")
        await _until(lambda: len(calls) == 7 and not supervisor.get_current().turn_active())

    run_async(monkeypatch, cfg, script, screen_parts=screen_parts)
    assert calls == [(p, m, f"http://{p}.invalid/v1", f"key-{p}", p) for p, m in (
        ("first", "model-a"), ("second", "model-b"), ("first", "worker-default"),
        ("third", "model-c"), ("first", "model-a"), ("third", "model-c"), ("first", "main-default"))]
    assert [selection["model"] for selection in picks] == (["worker-default"] if first == "/model" else [])


def test_a_worker_window_runs_the_commands_that_are_not_its_chats_as_main_does(monkeypatch, tmp_path):
    """`/model list`, `/model refresh` and `/compact auto` in a worker window
    do what they do in main, main's turn running or not."""
    monkeypatch.chdir(tmp_path)
    logins.save_login(logins.Login("first", "openai", provider_base_url="http://first.invalid/v1",
                                   provider_api_key="key-first"))
    monkeypatch.setenv("JS_MODEL", "first/model-a")
    _worker(tmp_path)
    listed, refreshed, release = [], [], asyncio.Event()
    monkeypatch.setattr(logins, "models_for_provider",
                        lambda *route: listed.append(route) or ["model-a", "model-b", "model-c"])
    monkeypatch.setattr(model_metadata, "force_refresh_model_catalog", lambda: refreshed.append(True))
    monkeypatch.setattr(picker, "pick_model", lambda **_kw: pytest.fail("the picker opened"))
    screen_parts = {}

    async def turn(*args, **kwargs):
        await release.wait()

    async def script(enter):
        await enter("main turn")
        await _until(supervisor.get_current().turn_active)
        await enter("/window new agent subagents/worker name child")
        shown = screen_parts["windows"].view().scrollback
        try:
            await enter("/model list 2")
            await settled()
            assert listed == [("first", "http://first.invalid/v1", "key-first")]
            assert "model-b" in _text(shown) and "model-c" not in _text(shown)
            await enter("/model refresh")
            assert refreshed == [True]
            for value, stored in (("off", False), ("on", True)):
                await enter(f"/compact auto {value}")
                assert settings.knob(settings_of(), "COMPACTION_AUTO") is stored
            await enter("/compact auto maybe")
            await settled()
            assert msgs.USAGE.text(usage="/compact auto") in _text(shown)
            assert msgs.WINDOW_COMPACT_NO_CHAT.text() not in _text(shown)
        finally:
            release.set()

    def settings_of():
        return subagents.window_opener.get().__self__.parent_context().config.settings

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(save_session=True), script, screen_parts=screen_parts)
