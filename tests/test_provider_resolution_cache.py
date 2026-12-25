"""The provider table and the login store are read once per version of their
files, not once per routing lookup."""

from __future__ import annotations

import importlib
import os
import pkgutil
import time

import pytest

from js import logins, model_metadata, paths, providers


@pytest.fixture
def tmp_logins_dir(tmp_path):
    logins.set_config_dir(tmp_path)
    yield tmp_path
    logins.set_config_dir(paths.login_store_dir())


def _count_calls(monkeypatch, module, name):
    calls = []
    original = getattr(module, name)

    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


def test_catalog_is_read_once_while_unchanged(monkeypatch):
    monkeypatch.setattr(providers, "_dynamic", None)
    reads = _count_calls(monkeypatch, providers.modelsdotdev, "iter_providers")
    first = providers._catalog_providers()
    assert providers._catalog_providers() is first
    assert providers.normalize_provider_id("groq") == "groq"
    assert len(reads) == 1


def test_js_offers_every_provider_the_sdk_has_a_client_for():
    from ai import providers as sdk
    from ai.providers.base import _PROVIDER_REGISTRY

    # A provider registers when its module loads, which js leaves to the first client it makes.
    for package in pkgutil.iter_modules(sdk.__path__):
        if package.ispkg:
            importlib.import_module(f"{sdk.__name__}.{package.name}.provider")
    assert providers._SDK_HANDLES == set(_PROVIDER_REGISTRY)


def test_catalog_is_read_again_when_a_refresh_replaces_it(monkeypatch, tmp_path):
    monkeypatch.setattr(providers, "_dynamic", None)
    reads = _count_calls(monkeypatch, providers.modelsdotdev, "iter_providers")
    providers._catalog_providers()
    refreshed = tmp_path / "refreshed.sqlite"
    refreshed.write_bytes(paths.model_catalog_db_path().read_bytes())
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: refreshed)
    providers._catalog_providers()
    newer = tmp_path / "newer.sqlite"
    newer.write_bytes(refreshed.read_bytes())
    os.replace(newer, refreshed)
    providers._catalog_providers()
    assert len(reads) == 3


def test_catalog_is_rechecked_after_the_recheck_interval(monkeypatch):
    monkeypatch.setattr(providers, "_dynamic", None)
    reads = _count_calls(monkeypatch, providers.modelsdotdev, "iter_providers")
    providers._catalog_providers()
    later = time.monotonic() + providers._CATALOG_RECHECK_S + 1
    monkeypatch.setattr(providers.time, "monotonic", lambda: later)
    providers._catalog_providers()
    assert len(reads) == 2


def test_logins_are_parsed_once_while_the_file_is_unchanged(tmp_logins_dir, monkeypatch):
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k1"))
    parses = _count_calls(monkeypatch, logins.tomllib, "load")
    assert logins.load_logins()["mine"].provider_api_key == "k1"
    assert logins.load_logins()["mine"].provider_api_key == "k1"
    assert len(parses) == 1


def test_logins_reload_after_a_write(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k1"))
    assert logins.load_logins()["mine"].provider_api_key == "k1"
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k2"))
    assert logins.load_logins()["mine"].provider_api_key == "k2"
    logins.remove_login("mine")
    assert logins.load_logins() == {}


def test_logins_reload_after_the_file_changes_underneath(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k1"))
    assert logins.load_logins()["mine"].provider_api_key == "k1"
    path = tmp_logins_dir / "logins.toml"
    # Another process rewriting the file: new inode via rename, as js does.
    tmp = path.with_suffix(".new")
    tmp.write_bytes(path.read_bytes().replace(b"k1", b"k2"))
    os.replace(tmp, path)
    assert logins.load_logins()["mine"].provider_api_key == "k2"


def test_a_caller_cannot_change_what_the_next_load_returns(tmp_logins_dir):
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k1"))
    loaded = logins.load_logins()
    loaded.pop("mine")
    assert "mine" in logins.load_logins()


def test_stat_only_lookups_are_cheap(tmp_logins_dir, monkeypatch):
    """The point of the cache: a routing lookup after the first costs stats,
    not a catalog read. A loose bound, far below one catalog parse."""
    logins.save_login(logins.Login(provider_id="mine", provider_api_key="k1"))
    providers.normalize_provider_id("mine")
    logins.load_logins()
    started = time.perf_counter()
    for _ in range(200):
        providers.normalize_provider_id("mine")
        logins.load_logins()
    assert time.perf_counter() - started < 0.5


def test_catalog_failure_degrades_to_no_dynamic_providers_and_retries(monkeypatch):
    """Offline fresh install: no catalog and the refresh fails. Builtins and
    unknown ids still resolve instead of raising, nothing is cached, and the
    next lookup tries the catalog again."""
    monkeypatch.setattr(providers, "_dynamic", None)
    calls = []

    def offline(*_args, **_kwargs):
        calls.append(1)
        raise RuntimeError("catalog refresh failed: offline")

    monkeypatch.setattr(model_metadata, "ensure_fresh_catalog", offline)
    assert providers._catalog_providers() == {}
    assert providers.normalize_provider_id("mylocal") in (None, "mylocal")
    assert providers.get_provider("anthropic") is not None
    providers._catalog_providers()
    assert len(calls) >= 2
    monkeypatch.undo()


def test_catalog_alias_rows_are_not_listed_twice(monkeypatch):
    """models.dev `xiaomi` is the builtin mimo's alias; it must not appear as a
    second login row that silently becomes mimo."""
    monkeypatch.setattr(providers, "_dynamic", None)
    ids = {provider.id.lower() for provider in providers._catalog_providers().values()}
    assert not ids & set(providers._ALIAS)
