"""JSON listing options and provider credential masking."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import cli, listings, logins, paths, providers


@pytest.fixture
def tmp_logins_dir(tmp_path: Path):
    """Isolate the login/cache store, like tests/test_logins.py."""
    logins.set_config_dir(tmp_path)
    yield tmp_path
    logins.set_config_dir(paths.login_store_dir())


def _stdout_json(capsys) -> object:
    out = capsys.readouterr().out
    # listings.print_json writes exactly one json.dumps line.
    assert out.endswith("\n")
    return json.loads(out)


# --------------------------------------------------------------------------
# --list-providers --json
# --------------------------------------------------------------------------

def test_providers_json_shape_and_sources(monkeypatch, tmp_logins_dir):
    # Make deepseek look env-configured; save a login for a different provider.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-deepseek")
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    logins.save_login(logins.Login(provider_id="mimo", provider_api_key="sk-mimo"))

    rows = listings.providers_json()

    assert isinstance(rows, list)
    # Every row is exactly {id, name, source}.
    for row in rows:
        assert set(row) == {"id", "name", "source"}
        assert isinstance(row["id"], str)
        assert isinstance(row["name"], str)
        assert row["source"] in {"login", "env", "registry", "custom"}

    by_id = {row["id"]: row for row in rows}
    # Builtin login providers are present.
    assert "deepseek" in by_id
    assert "mimo" in by_id
    # source precedence: login wins over env wins over registry.
    assert by_id["mimo"]["source"] == "login"
    assert by_id["deepseek"]["source"] == "env"


def test_providers_json_custom_saved_only_provider_appended(monkeypatch, tmp_logins_dir):
    # A saved login whose id is not in the known registry shows up as "custom".
    known = {p.id for p in providers.login_providers()}
    custom_id = "my-private-proxy-xyz"
    assert custom_id not in known
    logins.save_login(
        logins.Login(provider_id=custom_id, provider_base_url="http://proxy.test/v1", provider_api_key="sk-x")
    )

    rows = listings.providers_json()

    by_id = {row["id"]: row for row in rows}
    assert by_id[custom_id] == {"id": custom_id, "name": custom_id, "source": "custom"}


# --------------------------------------------------------------------------
# --list-logins --json  (secret masking is the point of this flag)
# --------------------------------------------------------------------------

def test_logins_json_empty_store(tmp_logins_dir):
    assert listings.logins_json() == []


def test_logins_json_hides_credentials_when_paranoid_mode_is_on(tmp_logins_dir, capsys):
    logins.save_login(logins.Login(
        provider_id="private-proxy", provider_api_key="key-secret",
        provider_headers={"Authorization": "Bearer header-secret"},
    ))

    assert cli.main(["--extra", "PARANOID_MODE=on", "--list-logins", "--json"]) == 0
    rows = _stdout_json(capsys)

    assert rows[0]["provider_id"] == "private-proxy"
    assert rows[0]["has_api_key"] is True
    assert all(secret not in json.dumps(rows) for secret in (
        "key-secret", "header-secret",
    ))


def test_auth_list_json_hides_credentials_only_when_paranoid_mode_is_on(tmp_logins_dir, monkeypatch, capsys):
    logins.save_login(logins.Login(
        provider_id="private-proxy", provider_api_key="key-secret",
        provider_headers={"Authorization": "Bearer header-secret"},
    ))

    assert cli.main(["auth", "list", "--json"]) == 0
    [row] = _stdout_json(capsys)  # a program logs in with it
    assert (row["provider_api_key"], row["provider_headers"]) == ("key-secret", {"Authorization": "Bearer header-secret"})

    monkeypatch.setenv("JS_PARANOID_MODE", "on")
    assert cli.main(["auth", "list", "--json"]) == 0
    rows = _stdout_json(capsys)

    assert rows[0]["provider_id"] == "private-proxy"
    assert rows[0]["has_api_key"] is True
    assert all(secret not in json.dumps(rows) for secret in (
        "key-secret", "header-secret",
    ))


def test_logins_json_shows_a_key_link_not_the_key_it_reads(tmp_logins_dir):
    path = tmp_logins_dir / "keys"
    path.write_text("FOO=sk-real\n")
    link = f"file:{path}:FOO"
    logins.save_login(logins.Login("box", provider_api_key_link=link))

    rows = listings.logins_json()

    assert rows[0]["provider_api_key"] == link
    assert rows[0]["has_api_key"] is True
    assert "sk-real" not in json.dumps(rows)


def test_json_flags_print_their_payload_as_one_json_line(monkeypatch, capsys):
    monkeypatch.setattr(listings, "providers_json", lambda: [{"id": "p"}])
    monkeypatch.setattr(listings, "logins_json", lambda: [{"provider_id": "l"}])

    assert cli.main(["--list-providers", "--json"]) == 0
    assert _stdout_json(capsys) == [{"id": "p"}]
    assert cli.main(["--list-logins", "--json"]) == 0
    assert _stdout_json(capsys) == [{"provider_id": "l"}]


# --------------------------------------------------------------------------
# js --list-models --json
# --------------------------------------------------------------------------

def test_models_json_shape_with_stubbed_provider(monkeypatch, tmp_logins_dir):
    # Stub the network boundary (logins.test_login_with_metadata) the way prompt-mode tests
    # stub stream_model, then assert the {"models": [...]} envelope.
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: (["m-alpha", "m-beta"], {}))

    assert sorted(listings.models_json()["models"]) == ["deepseek/m-alpha", "deepseek/m-beta"]


def test_models_json_error_path_is_json_and_returns_one(tmp_logins_dir, capsys, monkeypatch):
    # The full listing of a provider whose models cannot be fetched is an
    # error; cli wraps it as {"error": ...}, rc=1.
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))

    def unreachable(login):
        raise ConnectionError("down")

    monkeypatch.setattr(logins, "test_login_with_metadata", unreachable)
    rc = cli.main(["--list-models", "--json"])
    payload = _stdout_json(capsys)

    assert rc == 1
    assert isinstance(payload, dict)
    assert set(payload) == {"error"}
    assert isinstance(payload["error"], str)
    assert payload["error"]


def test_models_json_lists_the_rest_when_one_provider_is_down(tmp_logins_dir, capsys, monkeypatch):
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    logins.cache_models("opencode-go", ["b"])

    def unreachable(login):
        raise ConnectionError("down")

    monkeypatch.setattr(logins, "test_login_with_metadata", unreachable)

    assert cli.main(["--list-models", "--json"]) == 0
    assert _stdout_json(capsys) == {"models": ["opencode-go/b"]}


def test_models_json_no_arg_uses_config_provider(monkeypatch, tmp_logins_dir, capsys):
    # `js --list-models` with no word covers the provider the run's settings name.
    # Stub the network boundary and capture the cfg.
    seen: list[str | None] = []

    def fake_test_login(login):
        seen.append(login.provider_id)
        return ["cfg-model"], {}

    logins.save_login(
        logins.Login(
            provider_id="that-provider",
            sdk_provider_id="openai",
            provider_base_url="http://provider.test/v1",
            provider_api_key="sk-test",
        )
    )
    monkeypatch.setenv("JS_PROVIDER", "that-provider")
    monkeypatch.setattr(logins, "test_login_with_metadata", fake_test_login)

    rc = cli.main(["--list-models", "--json"])
    payload = _stdout_json(capsys)

    assert rc == 0
    assert payload == {"models": ["that-provider/cfg-model"]}
    assert seen == ["that-provider"]


def test_models_loads_the_preset_on_its_command_line(monkeypatch, tmp_logins_dir, tmp_path, capsys):
    # The provider `js --list-models` covers comes from the settings the command
    # line loads, a preset among them.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / ".js").mkdir(exist_ok=True)
    (tmp_path / ".js" / "jsrc.pick").write_text(
        "set PROVIDER openai\nset API_KEY fixture\nset MODEL preset-model\n", encoding="utf-8")
    logins.cache_models("openai", ["preset-model"])

    assert cli.main(["--list-models", "--json"]) == 0
    assert _stdout_json(capsys) == {"models": []}

    assert cli.main(["--list-models", "--json", "--preset", "pick"]) == 0
    assert _stdout_json(capsys) == {"models": ["openai/preset-model"]}


def test_models_human_output_is_provider_slash_model(monkeypatch, tmp_logins_dir, capsys):
    logins.save_login(logins.Login(provider_id="openai", provider_api_key="sk"))
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: (["gpt-5.4", "gpt-5.5"], {}))

    rc = listings.print_model_list("openai", None)
    out = capsys.readouterr().out

    assert rc == 0
    assert {"openai/gpt-5.4", "openai/gpt-5.5"} <= set(out.split())


def test_list_models_no_arg_covers_every_saved_login(monkeypatch, tmp_logins_dir, capsys):
    # A just-added provider must appear even when it is not the active one — the
    # listing spans saved logins, served from the model cache (offline-friendly).
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk"))
    logins.cache_models("opencode-go", ["glm-5.1", "glm-5.2"])
    logins.cache_models("deepseek", ["deepseek-v4-flash"])

    def _no_live(*_a, **_k):
        raise AssertionError("cache hit should avoid a live fetch")

    monkeypatch.setattr(logins, "test_login_with_metadata", _no_live)
    rc = listings.print_model_list(None, SimpleNamespace(provider_id=None))
    out = capsys.readouterr().out

    assert rc == 0
    assert "opencode-go/glm-5.1" in out
    assert "opencode-go/glm-5.2" in out
    assert "deepseek/deepseek-v4-flash" in out


def test_models_takes_its_words_as_one_search(monkeypatch):
    calls: list[str | None] = []
    monkeypatch.setattr(listings, "print_model_list", lambda term, cfg: calls.append(term) or 0)

    assert cli.main(["--list-models", "openai"]) == 0
    assert cli.main(["--list-models", "deepseek", "flash"]) == 0
    assert calls == ["openai", "deepseek flash"]


# --------------------------------------------------------------------------
# js --list-models WORD: a search over the full listing
# --------------------------------------------------------------------------

@pytest.fixture
def searchable(monkeypatch, tmp_logins_dir):
    """Two logged-in providers with cached lists and one without a key; the
    run's provider is none, so the listing is the saved logins."""
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk"))
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    logins.cache_models("deepseek", ["deepseek-v4-flash", "deepseek-v4-pro"])
    logins.cache_models("opencode-go", ["GLM-5.1", "deepseek-v4-flash", "kimi-k3"])
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: pytest.fail("cached search went online"))
    monkeypatch.setattr(listings, "_models_cached_or_live", _cached_only)


def _cached_only(provider_id, cfg):
    cached = logins.load_model_cache().get(provider_id)
    if cached is None:
        raise ValueError(listings.msgs.PROVIDER_NEEDS_KEY.said(provider=provider_id))
    return cached


def _search(capsys, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--list-models", *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _found(capsys, *argv: str) -> set[str]:
    """The models a search finds, from its JSON form; it exits 1 when there are none."""
    rc = cli.main(["--list-models", *argv, "--json"])
    models = _stdout_json(capsys)["models"]
    assert rc == (0 if models else 1)
    return set(models)


def test_list_models_term_keeps_the_models_containing_it(searchable, capsys):
    rc, out, _ = _search(capsys, "flash")
    assert rc == 0
    assert {"deepseek/deepseek-v4-flash", "opencode-go/deepseek-v4-flash"} <= set(out.split())
    assert "deepseek-v4-pro" not in out and "GLM-5.1" not in out and "kimi-k3" not in out


def test_list_models_term_is_case_insensitive(searchable, capsys):
    assert _found(capsys, "glm") == {"opencode-go/GLM-5.1"}
    assert _found(capsys, "FLASH") == {"deepseek/deepseek-v4-flash", "opencode-go/deepseek-v4-flash"}


def test_list_models_term_globs(searchable, capsys):
    assert _found(capsys, "v4-*o") == {"deepseek/deepseek-v4-pro"}
    assert _found(capsys, "k?mi") == {"opencode-go/kimi-k3"}


def test_list_models_words_must_all_match(searchable, capsys):
    assert _found(capsys, "deepseek", "flash") == {"deepseek/deepseek-v4-flash", "opencode-go/deepseek-v4-flash"}
    assert _found(capsys, "opencode", "FLASH") == {"opencode-go/deepseek-v4-flash"}


def test_list_models_caret_anchors_a_word_to_the_line_start(searchable, capsys):
    assert _found(capsys, "^deepseek", "flash") == {"deepseek/deepseek-v4-flash"}
    assert _found(capsys, "^opencode-go/d") == {"opencode-go/deepseek-v4-flash"}
    assert _found(capsys, "^v4") == set()


def test_list_models_provider_name_lists_its_models(searchable, capsys):
    assert {"deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-pro"} <= _found(capsys, "deepseek")
    # A provider with no saved login is searched when a word names it.
    logins.cache_models("mimo", ["mimo-v2"])
    assert _found(capsys, "MIMO") == {"mimo/mimo-v2"}


def test_list_models_search_skips_an_unlistable_provider(searchable, capsys):
    logins.save_login(logins.Login(provider_id="mimo", provider_api_key=""))
    rc, out, _ = _search(capsys, "flash")
    assert rc == 0
    assert "deepseek/deepseek-v4-flash" in out.split() and "mimo" not in out


def test_list_models_no_match_says_so(searchable, capsys):
    rc, out, err = _search(capsys, "ember")
    assert (rc, out) == (1, "")
    assert listings.msgs.MODEL_NO_MATCH.words(term="ember") in err

    logins.save_login(logins.Login(provider_id="mimo", provider_api_key=""))
    rc, out, err = _search(capsys, "ember", "x")
    skipped = listings.msgs.MODEL_SEARCH_NEEDS_KEY.text(provider="mimo")
    assert listings.msgs.MODEL_NO_MATCH_SKIPPED.words(term="ember x", skipped=skipped) in err


def test_models_search_json_is_the_matching_lines(searchable, capsys):
    assert cli.main(["--list-models", "^deepseek", "--json"]) == 0
    assert sorted(_stdout_json(capsys)["models"]) == ["deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-pro"]
    assert cli.main(["--list-models", "nothing-like-this", "--json"]) == 1
    assert _stdout_json(capsys) == {"models": []}


def test_models_words_stop_at_the_next_option(searchable, capsys):
    assert cli.main(["--list-models", "deepseek", "pro", "--json"]) == 0
    assert _stdout_json(capsys) == {"models": ["deepseek/deepseek-v4-pro"]}


@pytest.mark.parametrize("argv,missing", [
    (["--json", "--json-stream", "-p", "hello"], "--json-stream"),
    *[([flag], "--json") for flag in ("--list-sessions", "--list-providers", "--list-logins")],
    *[([flag, "--json-stream"], flag) for flag in ("--list-models", "--list-agents", "--list-sessions", "--list-providers", "--list-logins", "--verify")],
    *[([flag, "--json"], flag) for flag in ("--commit", "--compact", "--refresh-model-catalog") if flag != "--compact"],
    (["--compact", "session", "--json"], "--compact"),
    *[([flag, mode], flag) for flag in ("--help", "--help-full", "-h") for mode in ("--json", "--json-stream")],
])
def test_json_refusals_name_the_command(argv, missing, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert missing in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--list", "--logins-json", "--models-json", "--providers-json", "--list-model"])
def test_removed_and_abbreviated_flags_are_unknown(flag, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([flag])
    assert exc.value.code == 2
    assert flag in capsys.readouterr().err


def test_agent_listing_has_text_and_json_forms(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    agent = tmp_path / ".js" / "etc" / "agents" / "local-agent"
    agent.mkdir(parents=True)
    assert cli.main(["--list-agents"]) == 0
    assert "local-agent" in capsys.readouterr().out.split()
    assert cli.main(["--list-agents", "--json"]) == 0
    assert "local-agent" in [agent["name"] for agent in _stdout_json(capsys)["agents"]]


def test_verify_json(monkeypatch, capsys):
    from js import verify
    monkeypatch.setattr(verify, "verify", lambda agent: ["missing agent"])
    assert cli.main(["--verify", "bad", "--json"]) == 1
    assert _stdout_json(capsys) == {"ok": False, "errors": ["missing agent"]}


def test_text_and_json_model_listings_cover_the_same_cached_routes(monkeypatch, tmp_logins_dir, capsys):
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk"))
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    logins.cache_models("deepseek", ["a"])
    logins.cache_models("opencode-go", ["b"])
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: pytest.fail("cached listing went online"))
    cfg = SimpleNamespace(provider_id=None)
    assert listings.print_model_list(None, cfg) == 0
    text = [word for word in capsys.readouterr().out.split() if word.startswith(("deepseek/", "opencode-go/"))]
    assert sorted(text) == sorted(listings.models_json(cfg)["models"]) == ["deepseek/a", "opencode-go/b"]


# --------------------------------------------------------------------------
# js --list-models '<N': a filter on the blended price, (3 x input + output) / 4
# --------------------------------------------------------------------------

_PRICES = {
    # blended (3 x 0.15 + 0.6) / 4 = 0.2625; a long-context tier never counts
    "deepseek-v4-flash": [SimpleNamespace(input=0.15, output=0.6, min_context=0),
                          SimpleNamespace(input=9.0, output=9.0, min_context=200_000)],
    "deepseek-v4-pro": [SimpleNamespace(input=0.66, output=1.98, min_context=0)],  # 0.99
    "GLM-5.1": [SimpleNamespace(input=1.0, output=3.0, min_context=0)],  # 1.5
}


@pytest.fixture
def priced(searchable, monkeypatch):
    """The search fixture's models priced by name; kimi-k3 has no price."""
    monkeypatch.setattr(listings.model_metadata, "model_prices",
                        lambda model, provider=None: tuple(_PRICES[model]) if model in _PRICES else None)


def test_list_models_price_filter_keeps_models_under_a_blended_price(priced, capsys):
    flash = {"deepseek/deepseek-v4-flash", "opencode-go/deepseek-v4-flash"}
    assert _found(capsys, "<1.00") == flash | {"deepseek/deepseek-v4-pro"}
    assert _found(capsys, "<0.99") == flash
    assert _found(capsys, "<=0.99") == flash | {"deepseek/deepseek-v4-pro"}


def test_list_models_price_filter_over_and_unpriced_models_drop_out(priced, capsys):
    # kimi-k3 has no price: no price filter keeps it, whichever way it points.
    assert _found(capsys, ">1") == {"opencode-go/GLM-5.1"}
    assert _found(capsys, ">=0.99") == {"deepseek/deepseek-v4-pro", "opencode-go/GLM-5.1"}
    assert _found(capsys, ">=0") == {
        "deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-pro", "opencode-go/GLM-5.1",
        "opencode-go/deepseek-v4-flash"}
    assert _found(capsys, "kimi") == {"opencode-go/kimi-k3"}


def test_list_models_price_filter_and_words_must_all_hold(priced, capsys):
    assert _found(capsys, "^opencode", "<0.5") == {"opencode-go/deepseek-v4-flash"}
    assert _found(capsys, ">0.5", "<1") == {"deepseek/deepseek-v4-pro"}
    assert _found(capsys, "deepseek", "<0.5") == {"deepseek/deepseek-v4-flash", "opencode-go/deepseek-v4-flash"}
    rc, out, err = _search(capsys, "glm", "<1")
    assert (rc, out) == (1, "")
    assert listings.msgs.MODEL_NO_MATCH.words(term="glm <1") in err


@pytest.mark.parametrize("word", ["<", "<x", "<1.0.0", "<<1", ">=-1"])
def test_list_models_a_malformed_price_filter_is_refused(priced, capsys, word):
    rc, out, err = _search(capsys, word)
    assert (rc, out) == (2, "")
    assert listings.msgs.MODEL_PRICE_FILTER_BAD.text(word=word) in err
