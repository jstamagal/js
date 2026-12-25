from __future__ import annotations

import io
import json
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from login_screen import DOWN, DRAW, ENTER, ESC, drive

from js import (
    auth_cli,
    cli,
    listings,
    login_cli,
    logins,
    paths,
    providers,
)


@pytest.fixture(autouse=True)
def in_own_directory(monkeypatch, tmp_path):
    """js starts in this test's directory, so no .env above the checkout
    fills in a provider's environment."""
    monkeypatch.chdir(tmp_path)


def _reset_logins() -> None:
    logins.set_config_dir(paths.login_store_dir())


def _no_provider_env(monkeypatch, provider_id: str) -> None:
    provider = providers.provider_for_login(provider_id)
    for name in provider.api_key_env + provider.base_url_env + provider.model_env:
        monkeypatch.delenv(name, raising=False)


def _fetch(monkeypatch, models=(), metadata=None) -> list[logins.Login]:
    """Each login `js --login` checks is recorded; the endpoint lists `models`."""
    fetched: list[logins.Login] = []

    def fetch(login):
        fetched.append(login)
        return list(models), dict(metadata or {})

    monkeypatch.setattr(logins, "test_login_with_metadata", fetch)
    return fetched


def _at_a_terminal(monkeypatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_login_flags_log_in_to_the_named_provider(monkeypatch):
    _no_provider_env(monkeypatch, "deepseek")
    fetched = _fetch(monkeypatch)
    assert cli.main(["--login", "deepseek", "--api-key", "sk-typed", "--non-interactive"]) == 0
    assert [(login.provider_id, login.provider_api_key) for login in fetched] == [("deepseek", "sk-typed")]


@pytest.mark.parametrize("args", [
    ["box", "--provider", "deepseek", "--api", "openai-completions"],
    ["--api", "openai-completions"],
    [],
    ["nosuch"],
    ["--provider", "openai-completions"],
    ["--provider", "nosuch"],
    ["deepseek", "--test"],
    ["deepseek", "--all-models"],
])
def test_login_refuses_incomplete_or_conflicting_flags(args):
    assert auth_cli.main(["login", *args, "--base-url", "http://box.test/v1", "--api-key", "k",
                          "--add-model", "m", "--offline", "--non-interactive"]) == 2
    assert not logins.load_logins()


@pytest.mark.parametrize("args", [["--provider", "DeepSeek"], ["deepseek"]])
def test_login_uses_the_provider_id_as_the_name(args):
    assert auth_cli.main(["login", *args, "--api-key", "k", "--offline", "--non-interactive"]) == 0
    saved = logins.load_logins()
    assert list(saved) == ["deepseek"]
    assert saved["deepseek"].sdk_provider_id == "deepseek"
    assert saved["deepseek"].shape_provider_id is None


def test_auth_login_key_link_tracks_file_and_survives_model_edits(tmp_path, capsys):
    keys = tmp_path / "keys"
    keys.write_text('export BOX_KEY="sk-one"\n')
    link = f"file:{keys}:BOX_KEY"
    assert cli.main(["auth", "login", "box", "--api", "openai-completions", "--base-url", "http://127.0.0.1:9/v1",
                     "--api-key", link, "--offline", "--add-model", "m1"]) == 0
    saved = capsys.readouterr().out
    assert link in saved and "sk-one" not in saved
    path = logins.login_path()
    before = path.read_text()
    row = tomllib.loads(before)["box"]
    assert row["provider_api_key_link"] == link and "provider_api_key" not in row
    assert logins.load_logins()["box"].provider_api_key == "sk-one"
    keys.write_text("BOX_KEY=sk-two\n")
    assert logins.load_logins()["box"].provider_api_key == "sk-two"
    assert path.read_text() == before

    assert auth_cli.main(["login", "box", "--add-model", "m2", "--offline", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["api_key"] == link
    assert sorted(logins.load_model_cache()["box"]) == ["m1", "m2"]
    assert path.read_text() == before
    assert auth_cli.main(["list"]) == 0
    assert link in capsys.readouterr().out
    assert auth_cli.main(["list", "--json"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["provider_api_key"] == listed["api_key_link"] == link

    assert auth_cli.main(["login", "box", "--api-key", "k", "--offline"]) == 0
    row = tomllib.loads(path.read_text())["box"]
    assert row["provider_api_key"] == "k" and "provider_api_key_link" not in row
    assert keys.read_text() == "BOX_KEY=sk-two\n"
    capsys.readouterr()
    assert auth_cli.main(["list", "--json"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["api_key_link"] is None


def test_auth_login_broken_key_link_saves_nothing(tmp_path):
    assert auth_cli.main(["login", "deepseek", "--api-key", f"file:{tmp_path}/missing:X", "--offline"]) == 2
    assert not logins.login_path().exists()


def test_auth_login_stdin_and_prompt_accept_links_but_env_is_literal(monkeypatch, tmp_path):
    (tmp_path / "key").write_text("secret")
    link = "file:~/key"
    monkeypatch.setattr(sys, "stdin", io.StringIO(link + "\n"))
    assert auth_cli.main(["login", "deepseek", "--api-key", "-", "--offline"]) == 0
    monkeypatch.setattr(auth_cli, "_can_ask", lambda args: True)
    monkeypatch.setattr(auth_cli._Asker, "ask", lambda *args, **kwargs: link)
    assert auth_cli.main(["login", "openai", "--offline"]) == 0
    for name in ("openai", "deepseek"):
        login = logins.load_logins()[name]
        assert (login.provider_api_key, login.provider_api_key_link) == ("secret", link)
    monkeypatch.setenv("BOX_KEY", link)
    assert auth_cli.main(["login", "deepseek", "--api-key-env", "BOX_KEY", "--offline"]) == 0
    login = logins.load_logins()["deepseek"]
    assert (login.provider_api_key, login.provider_api_key_link) == (link, None)


def test_login_shape_changes_only_when_explicit(monkeypatch):
    fetched = _fetch(monkeypatch)
    flags = ["--offline", "--non-interactive"]
    assert cli.main(["--login", "box", "--provider", "deepseek", "--api-key", "k", *flags]) == 0
    assert logins.load_logins()["box"].shape_provider_id == "deepseek"
    assert cli.main(["--login", "box", "--api", "openai-completions", "--base-url", "http://box.test/v1",
                     *flags]) == 0
    assert logins.load_logins()["box"].shape_provider_id == "openai-completions"
    assert cli.main(["--models-edit", "box", "--add-model", "m", *flags]) == 0
    assert logins.load_logins()["box"].shape_provider_id == "openai-completions"
    assert logins.load_model_cache()["box"] == ["m"]
    assert cli.main(["--login", "box", "--provider", "deepseek", *flags]) == 0
    assert logins.load_logins()["box"].shape_provider_id == "deepseek"
    assert not fetched


def test_login_cli_provider_list_includes_first_class_shortcuts():
    rows = {provider.id: provider.display_name for provider in providers._BUILTINS}

    for provider_id in ("ollama", "llama.cpp", "mimo", "mimo-token-plan"):
        assert rows[provider_id].strip()


def test_login_registry_includes_modelsdotdev_provider(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    try:
        rows = {provider.id: provider.display_name for provider in providers.login_providers()}
        for provider_id in ("alibaba", "openai"):
            assert rows[provider_id].strip()
    finally:
        _reset_logins()


def test_opencode_go_anthropic_uses_anthropic_root_base_url():
    provider = providers.provider_for_login("opencode-go-anthropic")
    assert provider.default_base_url == "https://opencode.ai/zen/go"
    assert provider.base_url_env == ("OPENCODE_GO_ANTHROPIC_BASE_URL",)
    assert provider.models_list_validates_auth is False


def test_fetch_models_passes_through_live_list_without_allowlist(monkeypatch):
    # No client-side allowlist: whatever the endpoint serves is what the login
    # picker shows — including freshly shipped ids the old tuple would have hidden.
    import ai

    live = ["glm-5.2", "glm-5.1", "kimi-k2.7-code", "mimo-v2.5", "freshly-shipped"]

    class _FakeProvider:
        async def list_models(self):
            return live

        async def aclose(self):
            return None

    monkeypatch.setattr(ai, "get_provider", lambda *a, **k: _FakeProvider())
    login = logins.Login(
        provider_id="opencode-go",
        sdk_provider_id="openai",
        provider_base_url="https://opencode.ai/zen/go/v1",
        provider_api_key="k",
    )
    assert sorted(logins.test_login_with_metadata(login)[0]) == sorted(live)  # nothing filtered out


def test_an_anthropic_listing_is_read_to_its_last_page():
    class _Pages(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            ids, more = (["m3"], False) if "after_id=m2" in self.path else (["m1", "m2"], True)
            body = json.dumps({"data": [{"id": name} for name in ids], "has_more": more, "last_id": ids[-1]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        login = logins.Login(provider_id="anthropic-custom", provider_api_key="k",
                             provider_base_url=f"http://127.0.0.1:{server.server_port}")
        assert logins.test_login_with_metadata(login)[0] == ["m1", "m2", "m3"]
    finally:
        server.shutdown()


def test_run_login_caches_server_model_metadata(monkeypatch):
    _no_provider_env(monkeypatch, "vllm")
    metadata = {
        "served-model": logins.ModelCacheMetadata(
            context_window=32768,
            max_output_tokens=4096,
            training_context_window=262144,
        )
    }
    _fetch(monkeypatch, ["served-model"], metadata)

    assert cli.main(["--login", "vllm", "--base-url", "http://127.0.0.1:8000/v1", "--non-interactive"]) == 0
    assert logins.load_model_cache()["vllm"] == ["served-model"]
    cached = logins.cached_metadata("vllm")["served-model"]
    assert cached.context_window == 32768
    assert cached.max_output_tokens == 4096
    assert cached.training_context_window == 262144


def test_login_typed_extras_survive_cache_and_list_models(monkeypatch, capsys):
    _no_provider_env(monkeypatch, "openai")
    _fetch(monkeypatch, ["gpt-5.5", "gpt-5.3-codex-spark"])

    typed = ["--add-model", "gpt-5.4", "--add-model", "gpt-5.3-codex-spark", "--add-model", "gpt-5.4-mini"]
    assert cli.main(["--login", "openai", "--api-key", "sk", "--all-models", *typed]) == 0
    kept = ["gpt-5.3-codex-spark", "gpt-5.4", "gpt-5.4-mini", "gpt-5.5"]
    assert sorted(logins.load_model_cache()["openai"]) == kept

    capsys.readouterr()
    assert listings.print_model_list("openai", None) == 0
    listed = [word for word in capsys.readouterr().out.split() if word.startswith("openai/")]
    assert sorted(listed) == [f"openai/{model}" for model in kept]


def test_run_logout_reports_corrupt_logins_file_cleanly_instead_of_raising(monkeypatch, capsys):
    def boom(_provider_id):
        raise logins.LoginsCorruptError("logins.toml is broken")

    monkeypatch.setattr(logins, "remove_login", boom)
    assert cli.main(["--logout", "deepseek"]) == 1
    assert "logins.toml is broken" in capsys.readouterr().err


def test_logout_requires_a_provider():
    assert cli.main(["--logout"]) == 2


def test_logout_removes_the_login():
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    assert cli.main(["--logout", "deepseek"]) == 0
    assert "deepseek" not in logins.load_logins()


def test_top_level_cli_dispatches_login(monkeypatch):
    captured = {}

    def fake_short_name(command, argv):
        captured["args"] = (command, argv)
        return 0

    monkeypatch.setattr(auth_cli, "short_name", fake_short_name)
    assert cli.main(["--login", "deepseek"]) == 0
    assert captured == {"args": ("login", ["deepseek"])}


def test_top_level_cli_dispatches_models_edit(monkeypatch):
    captured = {}

    def fake_short_name(command, argv):
        captured["args"] = (command, argv)
        return 0

    monkeypatch.setattr(auth_cli, "short_name", fake_short_name)
    assert cli.main(["--models-edit", "deepseek"]) == 0
    assert captured == {"args": ("models-edit", ["deepseek"])}


def test_top_level_cli_dispatches_models_edit_from_console_argv(monkeypatch):
    captured = {}

    def fake_short_name(command, argv):
        captured["args"] = (command, argv)
        return 0

    monkeypatch.setattr(auth_cli, "short_name", fake_short_name)
    monkeypatch.setattr(sys, "argv", ["js", "--models-edit", "deepseek"])

    assert cli.main() == 0
    assert captured == {"args": ("models-edit", ["deepseek"])}


def test_login_without_a_terminal_fails_with_one_clear_error(monkeypatch, capsys):
    """The login screen needs stdin and stdout to be a terminal; without one
    `js --login` exits 2 with a message instead of a traceback."""

    class Stream:
        def __init__(self, tty):
            self.tty = tty

        def isatty(self):
            return self.tty

        def write(self, _text):
            return 0

        def flush(self):
            pass

    for stdin_tty, stdout_tty in ((False, True), (True, False)):
        monkeypatch.setattr(sys, "stdin", Stream(stdin_tty))
        monkeypatch.setattr(sys, "stdout", Stream(stdout_tty))
        assert cli.main(["--login"]) == 2
        err = capsys.readouterr().err
        assert err.strip() and "Traceback" not in err


def test_run_login_saves_a_server_whose_model_list_cannot_be_fetched(monkeypatch):
    _no_provider_env(monkeypatch, "vllm")

    def unreachable(_login):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(logins, "test_login_with_metadata", unreachable)

    # Saved anyway; the exit says the listing failed.
    assert cli.main(["--login", "vllm", "--base-url", "http://down.example:8000/v1", "--non-interactive"]) == 1
    assert logins.load_logins()["vllm"].provider_base_url == "http://down.example:8000/v1"


def test_login_defaults_survive_a_save_and_load(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    try:
        logins.save_login(logins.Login(
            provider_id="vllm", provider_base_url="http://x/v1",
            defaults={"CONTEXT_SIZE": 32768, "VISION": True},
            model_defaults={"org/model-a": {"TEMPERATURE": 0.6}},
        ))
        logins.set_config_dir(tmp_path)  # drop any cached parse
        login = logins.load_logins()["vllm"]
        assert login.defaults == {"CONTEXT_SIZE": 32768, "VISION": True}
        assert login.model_defaults == {"org/model-a": {"TEMPERATURE": 0.6}}
    finally:
        _reset_logins()


def test_effort_off_survives_a_save_and_load():
    from js import login_defaults

    values = login_defaults.parse("EFFORT=off")
    assert login_defaults.checked(values) == values


def test_provider_choices_show_saved_env_and_registry(monkeypatch):
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    for provider_id in ("deepseek", "alibaba"):
        _no_provider_env(monkeypatch, provider_id)

    sources = {row.id: row.source for row in login_cli.provider_choices()}

    assert sources["deepseek"] == "saved"
    assert sources["openai"] == "environment"
    assert sources["alibaba"] == "registry"
    # The bare API shapes are a custom endpoint's, not a provider of their own.
    assert "openai-completions" not in sources


def test_dialect_map_tags_anthropic_models():
    # claude-* on opencode is anthropic-dialect; glm-* is openai, which the
    # checklist leaves untagged. provider_config.npm must be read correctly
    # off the live catalog.
    tags = login_cli.dialect_map("opencode-go")
    assert tags["claude-opus-4-8"] == login_cli._NPM_DIALECT["@ai-sdk/anthropic"]
    assert tags["glm-5.2"] == "openai"


def test_mask_does_not_reveal_complete_keys_even_across_separators():
    for key in ("short", "sk-12345678x", "x" * 11, "sk-1234567890abcd"):
        masked = logins.mask_key(key)
        assert masked
        # A prefix + separator + suffix must not expose every character of a
        # short key. Checking contiguous substrings would miss that regression.
        displayed = iter(masked)
        assert not all(character in displayed for character in key)


def test_the_test_request_asks_one_plus_one_and_returns_the_answer(monkeypatch):
    sent = {}

    def stream_model(**kwargs):
        sent.update(kwargs)
        kwargs["on_text"]("2")
        return SimpleNamespace(text="2")

    monkeypatch.setattr(login_cli.model_client, "stream_model", stream_model)
    pieces: list[str] = []
    login = logins.Login("box", sdk_provider_id="openai", shape_provider_id="openai-completions",
                         provider_base_url="http://box:8000/v1", provider_api_key="k")
    assert login_cli.test_call(login, "m", pieces.append) == "2"
    assert pieces == ["2"]
    [message] = sent["messages"]
    assert login_cli.TEST_PROMPT in repr(message)
    # A custom endpoint not saved yet is reached through its API shape.
    assert (sent["provider_id"], sent["provider_base_url"], sent["model_id"]) == (
        "openai-completions", "http://box:8000/v1", "m")


def test_select_models_non_tty_keeps_all(monkeypatch):
    _no_provider_env(monkeypatch, "opencode-go")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    models = ["glm-5.2", "glm-5.1", "kimi-k2.7-code"]
    _fetch(monkeypatch, models)
    assert cli.main(["--login", "opencode-go", "--api-key", "sk"]) == 0
    assert sorted(logins.load_model_cache()["opencode-go"]) == sorted(models)


def test_login_without_a_terminal_keeps_every_fetched_model(monkeypatch):
    _no_provider_env(monkeypatch, "deepseek")
    _fetch(monkeypatch, ["m1", "m2"])
    assert cli.main(["--login", "deepseek", "--api-key", "sk"]) == 0
    assert sorted(logins.load_model_cache()["deepseek"]) == ["m1", "m2"]


def test_registered_local_placeholder_is_used_for_keyless_login(monkeypatch):
    _no_provider_env(monkeypatch, "vllm")
    fetched = _fetch(monkeypatch)
    assert cli.main(["--extra", "LOCAL_API_KEY_PLACEHOLDER=local-token", "--login", "vllm",
                     "--base-url", "http://127.0.0.1:8000/v1", "--non-interactive"]) == 0
    [login] = fetched
    assert login.provider_api_key == "local-token"


def test_the_update_form_changes_a_custom_endpoints_api_shape(monkeypatch):
    """A saved custom endpoint's Update form carries its API shape: the one
    picked there decides the SDK it is saved with."""
    logins.save_login(logins.Login(
        provider_id="mybox", provider_api_key="sk", provider_base_url="http://box.test/v1",
        sdk_provider_id="openai", shape_provider_id="openai-completions",
    ))
    _at_a_terminal(monkeypatch)
    # Enter opens mybox, u its form: API (anthropic-custom is two to the
    # right), address, key, headers, Save.
    drive(monkeypatch, ENTER + DRAW + "u" + DRAW + "\x1b[C\x1b[C" + DOWN * 4 + ENTER + DRAW + ESC + DRAW + "q")
    assert cli.main(["--login"]) == 0
    login = logins.load_logins()["mybox"]
    assert login.shape_provider_id == "anthropic-custom"
    assert login.sdk_provider_id == "anthropic"
