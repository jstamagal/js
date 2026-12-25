"""Tests for js.logins multi-provider login store."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest

from js import context_window, logins, messages as msgs, model_metadata, output, paths


@pytest.fixture
def tmp_logins_dir(tmp_path: Path, monkeypatch):
    logins.set_config_dir(tmp_path)
    yield tmp_path
    logins.set_config_dir(paths.login_store_dir())
def test_load_logins_degrades_to_empty_on_corrupt_file(tmp_logins_dir, capsys):
    # Read paths run on every routing/picker call and must never crash — a
    # malformed file is "no logins" here, named once.
    path = tmp_logins_dir / "logins.toml"
    path.write_bytes(b"not valid toml {{{")
    assert logins.load_logins() == {}
    assert str(path) in capsys.readouterr().err
    assert logins.load_logins() == {}
    assert str(path) not in capsys.readouterr().err


def test_save_login_refuses_to_overwrite_a_corrupt_file(tmp_logins_dir):
    path = tmp_logins_dir / "logins.toml"
    path.write_bytes(b"not valid toml {{{")
    with pytest.raises(logins.LoginsCorruptError):
        logins.save_login(logins.Login(provider_id="x", provider_api_key="k"))
    # Refusing means refusing: the corrupt bytes are untouched, not truncated
    # down to the one login this call knew about.
    assert path.read_bytes() == b"not valid toml {{{"


def test_remove_login_refuses_to_overwrite_a_corrupt_file(tmp_logins_dir):
    path = tmp_logins_dir / "logins.toml"
    path.write_bytes(b"not valid toml {{{")
    with pytest.raises(logins.LoginsCorruptError):
        logins.remove_login("x")
    assert path.read_bytes() == b"not valid toml {{{"


def test_save_login_writes_atomically_with_no_leftover_temp_file(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="a", provider_api_key="k"))
    # Files only: the suite's XDG isolation puts its own directories in this
    # same tmp dir, and a half-written login would be a file beside the store.
    names = {entry.name for entry in tmp_logins_dir.iterdir() if entry.is_file()}
    # The lock is on the directory (see logins.lock_path): no lock file.
    assert names == {"logins.toml"}


def test_save_and_load_login(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="sk-test"))
    loaded = logins.load_logins()
    assert "openai" in loaded
    assert loaded["openai"].provider_api_key == "sk-test"


@pytest.mark.parametrize("contents", [
    "BOX_KEY=secret",
    "export BOX_KEY=secret",
    "  export  BOX_KEY = 'secret'  ",
    'BOX_KEY=old\nBOX_KEY="secret"\nOTHER_BOX_KEY=wrong',
])
def test_key_link_reads_the_last_assignment(tmp_path, contents):
    (tmp_path / "my:keys").write_text(contents)
    assert logins.read_key_link("file:~/my:keys:BOX_KEY") == "secret"


def test_key_link_whole_file(tmp_path):
    path = tmp_path / "key:2"
    path.write_text("  first\nsecond\n")
    assert logins.read_key_link(f"file:{path}") == "first\nsecond"


@pytest.mark.parametrize("contents, suffix, error", [
    (None, ":BOX_KEY", msgs.KEY_LINK_UNREADABLE),
    ("OTHER=wrong", ":BOX_KEY", msgs.KEY_LINK_NO_VAR),
    ('BOX_KEY=old\nBOX_KEY=""', ":BOX_KEY", msgs.KEY_LINK_NO_VAR),
    ("  \n", "", msgs.KEY_LINK_EMPTY),
])
def test_key_link_rejects_missing_or_empty_keys(tmp_path, contents, suffix, error):
    path = tmp_path / "keys"
    if contents is not None:
        path.write_text(contents)
    with pytest.raises(logins.KeyLinkError) as caught:
        logins.read_key_link(f"file:{path}{suffix}")
    assert msgs.of_error(caught.value).message is error


def test_key_link_survives_store_edits_and_reports_each_failure_once(tmp_logins_dir, monkeypatch):
    path = tmp_logins_dir / "key"
    path.write_text("secret")
    link = f"file:{path}"
    logins.save_login(logins.Login("box", provider_api_key_link=link))
    logins.save_login(logins.Login("other", provider_api_key="plain"))
    logins.update_login("box", lambda login: replace(login, provider_base_url="http://box/v1"))
    assert logins.rename_login("box", "mine")
    assert logins.load_logins()["mine"].provider_api_key == "secret"
    path.unlink()
    notices = []
    monkeypatch.setattr(output, "notice", lambda message, **fields: notices.append((message, fields)))
    for _read in range(2):
        saved = logins.load_logins()
        assert saved["other"].provider_api_key == "plain"
        assert saved["mine"].provider_api_key is None
        assert saved["mine"].provider_api_key_link == link
    assert len(notices) == 1
    assert notices[0][0] is msgs.KEY_LINK_BROKEN
    assert notices[0][1]["name"] == "mine"
    path.write_text("")
    assert logins.load_logins()["mine"].provider_api_key is None
    assert len(notices) == 2
    path.write_text("restored")
    assert logins.load_logins()["mine"].provider_api_key == "restored"
    assert logins.remove_login("other")
    row = tomllib.loads(logins.login_path().read_text())["mine"]
    assert row["provider_api_key_link"] == link and "provider_api_key" not in row


def test_save_login_writes_private_file_mode(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="sk-test"))
    mode = logins.login_path().stat().st_mode & 0o777
    assert mode == 0o600


def test_a_linked_login_store_stays_a_link_and_is_closed_to_others(tmp_logins_dir):
    kept = tmp_logins_dir / "dotfiles" / "logins.toml"
    kept.parent.mkdir()
    kept.write_text('[box]\nprovider_api_key = "old"\n')
    kept.chmod(0o644)
    link = tmp_logins_dir / "logins.toml"
    link.symlink_to(kept)

    logins.save_login(logins.Login(provider_id="box", provider_api_key="new"))

    assert link.is_symlink() and tomllib.loads(kept.read_text())["box"]["provider_api_key"] == "new"
    assert kept.stat().st_mode & 0o777 == 0o600

def test_save_login_updates_existing(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="x", provider_api_key="old"))
    logins.save_login(logins.Login(provider_id="x", provider_api_key="new"))
    assert logins.load_logins()["x"].provider_api_key == "new"


def test_login_effective_provider_id_round_trip(tmp_logins_dir):
    logins.save_login(
        logins.Login(
            provider_id="my-proxy",
            sdk_provider_id="openai",
            provider_base_url="http://proxy.test/v1",
            provider_api_key="sk-proxy",
        )
    )
    loaded = logins.load_logins()["my-proxy"]
    assert loaded.effective_provider_id == "openai"
    assert loaded.provider_base_url == "http://proxy.test/v1"


def test_login_shape_provider_id_round_trip(tmp_logins_dir):
    logins.save_login(
        logins.Login(
            provider_id="my-responses-proxy",
            sdk_provider_id="openai",
            shape_provider_id="openai-responses",
            provider_base_url="http://proxy.test/v1",
            provider_api_key="sk-proxy",
        )
    )
    loaded = logins.load_logins()["my-responses-proxy"]
    assert loaded.sdk_provider_id == "openai"
    assert loaded.shape_provider_id == "openai-responses"


def test_test_login_uses_effective_provider_id(monkeypatch, tmp_logins_dir):
    captured = {}

    class Provider:
        async def list_models(self):
            return ["model-a"]

        async def aclose(self):
            captured["closed"] = True

    def fake_get_provider(provider_id, **kwargs):
        captured["provider_id"] = provider_id
        captured.update(kwargs)
        return Provider()

    monkeypatch.setattr(logins.ai, "get_provider", fake_get_provider)
    models, _ = logins.test_login_with_metadata(
        logins.Login(
            provider_id="my-proxy",
            sdk_provider_id="openai",
            provider_base_url="http://proxy.test/v1",
            provider_api_key="sk-proxy",
        )
    )

    assert models == ["model-a"]
    assert captured == {
        "provider_id": "openai",
        "base_url": "http://proxy.test/v1",
        "api_key": "sk-proxy",
        "headers": None,
        "closed": True,
    }


def test_test_login_with_metadata_reads_ids_and_limits_from_one_listing(monkeypatch, tmp_logins_dir):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx2.Response(200, json={"object": "list", "data": [
            {"id": "served-model", "object": "model", "max_model_len": 32768,
             "meta": {"n_ctx_train": 262144}},
            {"id": "plain-model", "object": "model"},
        ]})

    get_provider = logins.ai.get_provider
    monkeypatch.setattr(logins.ai, "get_provider", lambda *args, **kwargs: get_provider(
        *args, **kwargs, client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))))

    models, metadata = logins.test_login_with_metadata(
        logins.Login(
            provider_id="new-proxy",
            sdk_provider_id="openai",
            shape_provider_id="openai-completions",
            provider_base_url="http://proxy.test/v1",
            provider_api_key="sk-proxy",
        )
    )

    assert sorted(models) == ["plain-model", "served-model"]
    assert metadata == {"served-model": logins.ModelCacheMetadata(
        context_window=32768, training_context_window=262144)}
    [request] = requests
    assert str(request.url) == "http://proxy.test/v1/models"
    assert request.headers["authorization"] == "Bearer sk-proxy"


def test_remove_login(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="x", provider_api_key="k"))
    assert logins.remove_login("x") is True
    assert logins.load_logins() == {}
    assert logins.remove_login("x") is False


def test_model_cache_round_trip(tmp_logins_dir):
    logins.cache_models("openai", ["gpt-4o", "gpt-4.1"])
    cache = logins.load_model_cache()
    assert cache["openai"] == ["gpt-4o", "gpt-4.1"]


def test_model_cache_metadata_round_trip_keeps_old_list_view(tmp_logins_dir):
    logins.cache_models(
        "vllm",
        ["served-model"],
        metadata={
            "served-model": logins.ModelCacheMetadata(
                context_window=32768,
                max_output_tokens=4096,
                training_context_window=262144,
            )
        },
    )

    assert logins.load_model_cache()["vllm"] == ["served-model"]
    metadata = logins.cached_metadata("vllm")["served-model"]
    assert metadata.context_window == 32768
    assert metadata.max_output_tokens == 4096
    assert metadata.training_context_window == 262144


def test_model_cache_metadata_parser_prefers_served_limit_over_n_ctx_train(tmp_logins_dir):
    metadata = logins.metadata_from_openai_models_payload(
        {
            "data": [
                {
                    "id": "served-model",
                    "max_model_len": 32768,
                    "context_window": 0,
                    "meta": {"n_ctx_train": 262144},
                    "max_output_tokens": 4096,
                },
                {
                    "id": "train-only",
                    "max_model_len": 0,
                    "context_window": 0,
                    "meta": {"n_ctx_train": 262144},
                },
            ]
        }
    )

    assert metadata["served-model"].context_window == 32768
    assert metadata["served-model"].training_context_window == 262144
    assert metadata["served-model"].max_output_tokens == 4096
    assert metadata["train-only"].context_window is None
    assert metadata["train-only"].training_context_window == 262144


def test_runtime_resolves_server_cached_metadata_before_catalog(monkeypatch, tmp_logins_dir):
    logins.cache_models(
        "vllm",
        ["served-model", "train-only"],
        metadata={
            "served-model": logins.ModelCacheMetadata(
                context_window=32768,
                max_output_tokens=4096,
                training_context_window=262144,
            ),
            "train-only": logins.ModelCacheMetadata(training_context_window=262144),
        },
    )
    monkeypatch.setattr(model_metadata, "probe_local_context_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(model_metadata, "context_window", lambda model, _provider: 500000 if model == "train-only" else 999999)
    monkeypatch.setattr(model_metadata, "max_output_tokens", lambda _model, _provider: 1234)

    assert context_window.resolve_context_window("served-model", "vllm") == 32768
    assert model_metadata.resolve_max_output("served-model", "vllm") == 4096
    assert context_window.resolve_context_window("train-only", "vllm") == 262144


def test_runtime_does_not_use_n_ctx_train_as_context_without_fallback(monkeypatch, tmp_logins_dir):
    logins.cache_models(
        "vllm",
        ["train-only"],
        metadata={"train-only": logins.ModelCacheMetadata(training_context_window=262144)},
    )
    monkeypatch.setattr(model_metadata, "probe_local_context_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(model_metadata, "context_window", lambda _model, _provider: None)

    assert context_window.resolve_context_window("train-only", "vllm") is None


def test_remove_login_clears_cache(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="x", provider_api_key="k"))
    logins.cache_models("x", ["a", "b"])
    logins.remove_login("x")
    assert "x" not in logins.load_model_cache()


def test_login_path_creates_dir(tmp_path: Path, monkeypatch):
    new_dir = tmp_path / "fresh"
    logins.set_config_dir(new_dir)
    path = logins.login_path()
    assert path.parent.exists()
    logins.set_config_dir(Path.home() / ".js" / "logins")
