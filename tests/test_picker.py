from __future__ import annotations

import asyncio
import signal
from pathlib import Path

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.input import DummyInput, create_pipe_input
from prompt_toolkit.layout import BufferControl, Layout, Window
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output import DummyOutput

from js import logins, paths, picker, providers


def test_model_picker_accepts_action_keys():
    from prompt_toolkit.input import DummyInput

    state = picker.ModelPicker()
    app = state.application(input=DummyInput(), output=DummyOutput(), keymap={"focus": (("z",),)})
    app.key_bindings.get_bindings_for_keys(("z",))[0].handler(None)
    assert state.focus == "models"


def _reset_logins() -> None:
    logins.set_config_dir(paths.login_store_dir())


async def _drive(state: picker.ModelPicker, *keys: str):
    """Run the picker app, typing each key in turn; return the app's result."""
    with create_pipe_input() as pipe:
        app = state.application(input=pipe, output=DummyOutput())
        task = asyncio.ensure_future(app.run_async())
        for key in keys:
            await asyncio.sleep(0.05)
            pipe.send_text(key)
        return await asyncio.wait_for(task, timeout=10)


def test_model_picker_opens_without_logins(tmp_path: Path):
    logins.set_config_dir(tmp_path)

    async def smoke() -> None:
        state = picker.ModelPicker()
        assert state.provider_rows == []
        assert await _drive(state, "\r", "q") is None

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


@pytest.mark.parametrize("cancel_key", ["q", "\x1b", "\x03"])
def test_model_picker_shows_saved_login_models(tmp_path: Path, cancel_key: str):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.cache_models("deepseek", ["deepseek-v4-flash"])

    async def smoke() -> None:
        state = picker.ModelPicker(provider_id="deepseek", model="deepseek-v4-flash")
        assert state.provider_index == 0
        assert state.model_index == 0
        assert state.model_rows[0].id == "deepseek-v4-flash"
        # With a model selectable, each cancel key closes the picker with no choice.
        assert await _drive(state, cancel_key) is None

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


def test_provider_rows_include_saved_logins_only(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))

    try:
        rows = {row.id: row for row in picker.ModelPicker().provider_rows}
        assert rows["deepseek"].source == "login"
        assert "ollama" not in rows
        assert "openai" not in rows
    finally:
        _reset_logins()


def test_model_rows_use_cache_before_provider_default(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.cache_models("deepseek", ["cached-model"])
    try:
        rows = picker.ModelPicker(provider_id="deepseek").model_rows
        assert [row.id for row in rows] == ["cached-model"]
    finally:
        _reset_logins()


def test_model_rows_require_cached_models(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    try:
        rows = picker.ModelPicker(provider_id="deepseek").model_rows
        assert rows == []
    finally:
        _reset_logins()


def test_model_rows_are_exactly_the_cache(tmp_path: Path):
    # the picker used to splice in a hardcoded model id to paper over a stale
    # listing; the listing is fixed at the source now, so it shows the cache
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="sk-test"))
    logins.cache_models("openai", ["codex-auto-review", "gpt-5.4", "gpt-5.6-sol"])
    try:
        rows = picker.ModelPicker(provider_id="openai").model_rows
        assert sorted(row.id for row in rows) == ["codex-auto-review", "gpt-5.4", "gpt-5.6-sol"]
    finally:
        _reset_logins()


def test_picker_fetch_action_updates_model_cache(monkeypatch, tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))

    async def fake_fetch(_login):
        return ["fresh-model"], {}

    monkeypatch.setattr(logins, "fetch_models_with_metadata", fake_fetch)

    async def smoke() -> None:
        state = picker.ModelPicker(provider_id="deepseek")
        assert await _drive(state, "f", "q") is None
        assert logins.load_model_cache()["deepseek"] == ["fresh-model"]
        assert state.model_rows[0].id == "fresh-model"

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


def test_picker_refresh_keeps_a_model_selected_while_the_fetch_waits(monkeypatch, tmp_path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="offline-key"))
    logins.cache_models("deepseek", ["initial", "chosen"])

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(_login):
            started.set()
            await release.wait()
            return ["new", "chosen", "initial"], {}

        monkeypatch.setattr(logins, "fetch_models_with_metadata", fetch)
        state = picker.ModelPicker(provider_id="deepseek", model="initial")
        task = asyncio.create_task(state.fetch())
        await started.wait()
        state.toggle_focus()
        ids = [row.id for row in state.model_rows]
        state.move(ids.index("chosen") - ids.index("initial"))
        release.set()
        await task

        assert state.selection()["model"] == "chosen"

    try:
        asyncio.run(scenario())
    finally:
        _reset_logins()


def test_picker_enter_selects_model(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.cache_models("deepseek", ["deepseek-v4-flash"])

    async def smoke() -> None:
        state = picker.ModelPicker(provider_id="deepseek", model="deepseek-v4-flash")
        assert await _drive(state, "\t", "\r") == {
            "provider_id": "deepseek",
            "provider_base_url": None,
            "provider_api_key": "sk-test",
            "provider_headers": {},
            "model": "deepseek-v4-flash",
        }

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


def test_picker_switching_provider_does_not_leak_prior_base_or_key(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_base_url="https://api.deepseek.com", provider_api_key="sk-deepseek"))
    logins.save_login(logins.Login(provider_id="ollama", provider_base_url="http://ollama.test/v1", provider_api_key="ollama"))
    logins.cache_models("deepseek", ["deepseek-v4-flash"])
    logins.cache_models("ollama", ["gemma4:e2b"])

    async def smoke() -> None:
        state = picker.ModelPicker(
            provider_id="deepseek",
            provider_base_url="https://api.deepseek.com",
            provider_api_key="sk-deepseek",
            model="deepseek-v4-flash",
        )
        # An arrow moves to the other provider, tab to the model pane.
        arrow = "\x1b[B" if state.provider_rows[0].id == "deepseek" else "\x1b[A"
        assert await _drive(state, arrow, "\t", "\r") == {
            "provider_id": "ollama",
            "provider_base_url": "http://ollama.test/v1",
            "provider_api_key": "ollama",
            "provider_headers": {},
            "model": "gemma4:e2b",
        }

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


def test_a_route_on_no_login_is_its_own_row_and_the_one_picked(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-deepseek"))
    logins.cache_models("deepseek", ["deepseek-v4-flash"])

    async def smoke() -> None:
        for provider_id in ("openai-completions", "nobody-knows-it", None):
            state = picker.ModelPicker(provider_id=provider_id, provider_base_url="http://box:8080/v1",
                                       provider_api_key="sk-route", provider_headers={"A": "b"}, model="qwen:27b")
            assert sorted(row.id for row in state.provider_rows) == sorted([provider_id or "", "deepseek"])
            assert await _drive(state, "\t", "\r") == {
                "provider_id": provider_id,
                "provider_base_url": "http://box:8080/v1",
                "provider_api_key": "sk-route",
                "provider_headers": {"A": "b"},
                "model": "qwen:27b",
            }

    try:
        asyncio.run(smoke())
    finally:
        _reset_logins()


def test_model_picker_draws_on_a_narrow_terminal(tmp_path: Path):
    # 40 columns leave the models' pane less than none: drawing it never ended.
    logins.set_config_dir(tmp_path)

    def hung(*_args) -> None:
        raise TimeoutError("the picker is still drawing")

    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)
    try:
        app = picker.ModelPicker().application(input=DummyInput(), output=DummyOutput())
        for columns in (1, 20, 39, 40, 41, 80):
            with set_app(app):
                app.layout.container.write_to_screen(
                    Screen(), None, WritePosition(0, 0, columns, 5), "", False, None)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
        _reset_logins()


def test_keys_typed_after_a_picker_closes_reach_the_app_under_it_and_one_open_ends_with_that_app(tmp_path: Path):
    logins.set_config_dir(tmp_path)

    async def scenario() -> str:
        with create_pipe_input() as pipe:
            line = Buffer()
            host = Application(Layout(Window(BufferControl(line))), input=pipe, output=DummyOutput())
            running = asyncio.ensure_future(host.run_async())
            await asyncio.sleep(0.05)

            async def opened() -> asyncio.Future:
                app = picker.ModelPicker().application(input=pipe, output=DummyOutput())
                with set_app(host):
                    modal = asyncio.ensure_future(asyncio.to_thread(picker.run_modal, app))
                await asyncio.sleep(0.2)
                return modal

            modal = await opened()
            pipe.send_text("\x03quit")
            assert await asyncio.wait_for(modal, timeout=10) is None
            modal = await opened()
            host.exit()
            ended, _ = await asyncio.wait([running], timeout=10)
            if not ended:
                pipe.send_text("\x03")
            await asyncio.wait([running, modal])
            assert ended, "the app under the picker waited for it"
            return line.text

    try:
        assert asyncio.run(scenario()) == "quit"
    finally:
        _reset_logins()


def test_provider_registry_shapes_for_picker_shortcuts():
    assert providers.provider_for_login("ollama").effective_sdk_provider_id == "openai"
    assert providers.provider_for_login("llama.cpp").default_base_url == "http://127.0.0.1:8080/v1"
