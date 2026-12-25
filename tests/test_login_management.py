"""Provider management uses real stores and the login screen, driven headless."""
import re
import sys

import pytest
from login_screen import CLEAR_LINE, DOWN, DRAW, END, ENTER, ESC, SPACE, drive

from js import cli, listings, logins, messages as msgs


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    logins.set_config_dir(tmp_path)
    monkeypatch.chdir(tmp_path)


def js_login(monkeypatch, keys: str, *argv: str) -> int:
    """`js auth login` (or ``argv``) at a terminal, its screen typed ``keys``."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    drive(monkeypatch, keys)
    return cli.main(list(argv) or ["auth", "login"])


# The screen's keys: with one saved provider, Enter opens it; m opens its
# models, u its form; Escape goes back, q leaves the screen from a tab.
OPEN = ENTER + DRAW
LEAVE = ESC + DRAW + ESC + DRAW + "q"


def test_rename_preserves_login_and_cache_metadata(tmp_path):
    from dataclasses import replace

    original = logins.Login("mine", sdk_provider_id="openai", shape_provider_id="openai-responses",
                            provider_api_key="secret", provider_headers={"X-Key": "value"},
                            defaults={"TEMPERATURE": 0.5}, model_defaults={"model": {"TEMPERATURE": 0.2}})
    logins.save_login(original)
    metadata = {"model": logins.ModelCacheMetadata(context_window=32768)}
    logins.cache_models("mine", ["model"], metadata=metadata)
    assert logins.rename_login("mine", "renamed")
    assert logins.load_logins() == {"renamed": replace(original, provider_id="renamed")}
    assert logins.load_model_cache() == {"renamed": ["model"]}
    assert logins.cached_metadata("renamed") == metadata


@pytest.mark.parametrize("target", ["taken", "TAKEN", "bad/name", "'cpa", "", "openai"])
def test_rename_rejects_collisions_and_invalid_names(target, tmp_path):
    logins.save_login(logins.Login("mine"))
    logins.save_login(logins.Login("taken"))
    logins.cache_models("mine", ["model"])
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError):
        logins.rename_login("mine", target)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_rename_repairs_malformed_source_provider():
    from dataclasses import replace

    original = logins.Login("'cpa", sdk_provider_id="openai", shape_provider_id="cliproxyapi",
                            provider_api_key="secret", provider_base_url="http://localhost:8317/v1")
    logins.save_login(original)
    original = logins.load_logins()["'cpa"]
    metadata = {"gpt": logins.ModelCacheMetadata(context_window=32768)}
    logins.cache_models("'cpa", ["gpt"], metadata=metadata)
    assert logins.rename_login("'cpa", "cpa")
    assert logins.load_logins() == {"cpa": replace(original, provider_id="cpa")}
    assert logins.load_model_cache() == {"cpa": ["gpt"]}
    assert logins.cached_metadata("cpa") == metadata


def test_rename_registered_provider_preserves_endpoint_and_transport():
    from js import providers

    original = providers.get_provider("deepseek")
    logins.save_login(logins.Login("deepseek", provider_api_key="secret"))
    assert logins.rename_login("deepseek", "my-deepseek")
    renamed = logins.load_logins()["my-deepseek"]
    assert renamed.sdk_provider_id == original.effective_sdk_provider_id
    assert renamed.provider_base_url == original.default_base_url
    assert providers.get_provider("my-deepseek").transport == original.transport


def test_rename_preserves_unknown_fields_and_cache_records(tmp_path):
    import json
    import tomllib

    (tmp_path / "logins.toml").write_text('[mine]\nprovider_api_key = "secret"\nfuture_field = "keep"\n')
    raw = {"mine": {"models": ["model"], "future_metadata": {"key": "value"}}, "other": ["else"]}
    (tmp_path / "models-cache.json").write_text(json.dumps(raw))
    assert logins.rename_login("mine", "renamed")
    with (tmp_path / "logins.toml").open("rb") as f:
        assert tomllib.load(f)["renamed"]["future_field"] == "keep"
    assert json.loads((tmp_path / "models-cache.json").read_text()) == {
        "renamed": raw["mine"], "other": raw["other"],
    }


def test_rename_cache_write_failure_restores_login(monkeypatch, tmp_path):
    logins.save_login(logins.Login("mine", provider_api_key="secret"))
    logins.cache_models("mine", ["model"])
    before = (tmp_path / "logins.toml").read_bytes()

    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(logins, "_write_raw_model_cache", fail)
    with pytest.raises(OSError, match="disk full"):
        logins.rename_login("mine", "renamed")
    assert (tmp_path / "logins.toml").read_bytes() == before
    assert logins.load_model_cache() == {"mine": ["model"]}


def test_rename_refuses_unreadable_cache_without_changing_login(tmp_path):
    logins.save_login(logins.Login("mine"))
    before = (tmp_path / "logins.toml").read_bytes()
    (tmp_path / "models-cache.json").write_text("{")
    with pytest.raises(ValueError):
        logins.rename_login("mine", "renamed")
    assert (tmp_path / "logins.toml").read_bytes() == before


def test_registry_picker_accepts_direct_typeahead(monkeypatch):
    # a opens the registry picker; typing "deeps" and Enter picks deepseek,
    # then its form's Fetch (address, key, headers, Fetch) lists its models.
    for name in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    fetched = []
    monkeypatch.setattr(logins, "test_login_with_metadata",
                        lambda login: fetched.append(login.provider_id) or ([], {}))
    assert js_login(monkeypatch, "a" + DRAW + "deeps" + ENTER + DRAW + DOWN + "sk" + DOWN + DOWN + ENTER + DRAW
                    + ESC + DRAW + ESC + DRAW + ESC + DRAW + ESC + DRAW + "q") == 0
    assert fetched == ["deepseek"]


def test_invalid_custom_provider_name_is_refused_on_the_form(monkeypatch):
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda _login: pytest.fail("invalid name was fetched"))
    # c opens the custom endpoint form: name, API, address, key, headers,
    # Fetch. The name is refused where it is typed.
    frames = drive(monkeypatch, "c" + DRAW + "'cpa" + DOWN * 5 + ENTER + DRAW + ESC + DRAW + "q")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.main(["auth", "login"]) == 0
    assert logins.load_logins() == {}
    assert any(msgs.LOGIN_BAD_NAME.text() in frame for frame in frames)


def test_manager_rename_and_delete_shortcuts(monkeypatch):
    logins.save_login(logins.Login("mine", sdk_provider_id="openai"))
    logins.cache_models("mine", ["model"])
    # r renames on the screen; d asks first and y removes.
    assert js_login(monkeypatch, "r" + DRAW + CLEAR_LINE + "renamed" + ENTER + DRAW + "d" + DRAW + "y" + DRAW
                    + "q") == 0
    assert logins.load_logins() == {}
    assert logins.load_model_cache() == {}


def test_manager_displays_saved_details_with_masked_credentials(monkeypatch):
    monkeypatch.setenv("JS_PARANOID_MODE", "on")
    logins.save_login(logins.Login("mine", provider_base_url="http://localhost:8000/v1",
                                   provider_api_key="private-key-1234567890"))
    logins.cache_models("mine", [f"model-{i}" for i in range(37)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    frames = drive(monkeypatch, OPEN + LEAVE)
    assert cli.main(["auth", "login"]) == 0
    output = "\n".join(frames)
    assert "http://localhost:8000/v1" in output
    assert "private-key-1234567890" not in output
    assert re.search(r"\b37\b", output)  # displayed cache count, independent of wording


def test_manager_removes_provider_and_cache(monkeypatch):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["model"])
    # Remove is the saved provider's last action; it asks first and y removes.
    assert js_login(monkeypatch, OPEN + END + ENTER + DRAW + "y" + DRAW + "q") == 0
    assert logins.load_logins() == {}
    assert logins.load_model_cache() == {}


def test_models_add_works_with_empty_cache_and_deduplicates(monkeypatch):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["first"])
    assert js_login(monkeypatch, OPEN + "m" + DRAW + "+" + DRAW + " first, first, second, " + ENTER + DRAW + ENTER
                    + DRAW + LEAVE) == 0
    assert logins.load_model_cache()["mine"] == ["first", "second"]


def test_models_refetch_curates_live_list_and_preserves_metadata(monkeypatch):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["old"])
    metadata = {"new": logins.ModelCacheMetadata(context_window=12345)}
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda _: (["new", "other"], metadata))
    # r re-fetches: new and other come in new, not kept; old is no longer
    # listed. Space keeps new and moves on to other; old, below it, is
    # dropped; Enter saves.
    assert js_login(monkeypatch, OPEN + "m" + DRAW + "r" + DRAW + SPACE + DOWN + SPACE + DRAW + ENTER + DRAW
                    + LEAVE) == 0
    assert logins.load_model_cache()["mine"] == ["new"]
    assert logins.cached_metadata("mine") == metadata


def test_models_refetch_failure_leaves_cache_unchanged(monkeypatch):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["old"])

    def fail(_):
        raise RuntimeError("offline")

    monkeypatch.setattr(logins, "test_login_with_metadata", fail)
    frames = drive(monkeypatch, OPEN + "m" + DRAW + "r" + DRAW + ESC + DRAW + LEAVE)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.main(["auth", "login"]) == 0
    assert logins.load_model_cache()["mine"] == ["old"]
    assert any("offline" in frame for frame in frames)


def test_manager_model_edit_search_persists_choices(monkeypatch):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["alpha", "beta", "gamma"])
    # / filters to beta; space drops it; Enter leaves the filter, Escape
    # clears it, Enter saves.
    assert js_login(monkeypatch, OPEN + "m" + DRAW + "/" + DRAW + "beta" + DRAW + SPACE + ENTER + DRAW + ESC + DRAW
                    + ENTER + DRAW + LEAVE) == 0
    assert logins.load_model_cache()["mine"] == ["alpha", "gamma"]


def test_update_keeps_the_saved_key_and_clears_on_empty(monkeypatch):
    logins.save_login(logins.Login("mine", provider_base_url="http://old/v1", provider_api_key="old",
                                   provider_headers={"Secret": "token"}))
    # The form holds the saved address, key and headers; Save keeps them.
    assert js_login(monkeypatch, OPEN + "u" + DRAW + DOWN + DOWN + DOWN + ENTER + DRAW + LEAVE) == 0
    saved = logins.load_logins()["mine"]
    assert (saved.provider_base_url, saved.provider_api_key) == ("http://old/v1", "old")
    assert saved.provider_headers == {"Secret": "token"}
    # Emptied, each field clears; an unknown provider needs no key.
    assert js_login(monkeypatch, OPEN + "u" + DRAW + CLEAR_LINE + DOWN + CLEAR_LINE + DOWN + CLEAR_LINE + DOWN
                    + ENTER + DRAW + LEAVE) == 0
    saved = logins.load_logins()["mine"]
    assert saved.provider_base_url is None
    assert saved.provider_api_key in (None, "x")
    assert saved.provider_headers == {}


def test_model_refetch_cancel_preserves_cache_bytes(monkeypatch, tmp_path):
    logins.save_login(logins.Login("mine"))
    logins.cache_models("mine", ["old"])
    before = (tmp_path / "models-cache.json").read_bytes()
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda _: (["new"], {}))
    # Re-fetched, then left: the checklist asks first and y leaves it.
    assert js_login(monkeypatch, OPEN + "m" + DRAW + "r" + DRAW + SPACE + ESC + DRAW + "y" + DRAW + LEAVE) == 0
    assert (tmp_path / "models-cache.json").read_bytes() == before


def test_deselect_all_keeps_the_model_list_empty_without_network(monkeypatch, capsys):
    logins.save_login(logins.Login("mine", sdk_provider_id="openai"))
    logins.cache_models("mine", ["old"])
    assert js_login(monkeypatch, "a" + ENTER + DRAW + LEAVE, "auth", "models", "mine") == 0
    capsys.readouterr()
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda *_: pytest.fail("empty curated cache must not fetch"))
    assert listings.print_model_list(None, None) == 0
    assert capsys.readouterr().out == ""
    # The login is still there, and a provider that could not be listed raises.
    assert set(logins.load_logins()) == {"mine"}
    assert listings.models_json() == {"models": []}
