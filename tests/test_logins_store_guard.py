"""logins.toml hand edits: a malformed section must never crash a read, and
must never be silently dropped by the next write."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from js import logins, paths


@pytest.fixture
def store(tmp_path: Path):
    logins.set_config_dir(tmp_path)
    yield tmp_path
    logins.set_config_dir(paths.login_store_dir())


def test_load_logins_survives_wrong_types_and_quarantines_the_section(store, capsys):
    (store / "logins.toml").write_text(
        "[probe]\nprovider_id = 5\nprovider_api_key = 5\n"
        "[good]\nprovider_id = \"good\"\nprovider_api_key = \"k\"\n",
        encoding="utf-8",
    )
    loaded = logins.load_logins()  # must not raise (routing/picker call this on every turn)
    assert "probe" not in loaded
    assert loaded["good"].provider_api_key == "k"
    assert "probe" in capsys.readouterr().err


def test_save_login_keeps_a_quarantined_section_verbatim(store):
    (store / "logins.toml").write_text(
        "[probe]\nprovider_id = 5\nfuture_field = \"keep me\"\n",
        encoding="utf-8",
    )
    logins.load_logins()
    logins.save_login(logins.Login(provider_id="other", provider_api_key="k"))
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert data["probe"] == {"provider_id": 5, "future_field": "keep me"}
    assert data["other"]["provider_api_key"] == "k"


def test_remove_login_keeps_a_quarantined_section_verbatim(store):
    (store / "logins.toml").write_text(
        "[probe]\nprovider_id = 5\n[other]\nprovider_id = \"other\"\nprovider_api_key = \"k\"\n",
        encoding="utf-8",
    )
    assert logins.remove_login("other") is True
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert data == {"probe": {"provider_id": 5}}


def test_unknown_keys_in_a_good_section_round_trip(store):
    # A newer js may write a field this checkout does not know; saving another
    # login must not strip it.
    (store / "logins.toml").write_text(
        "[good]\nprovider_id = \"good\"\nprovider_api_key = \"k\"\nnew_field = 1\n",
        encoding="utf-8",
    )
    logins.save_login(logins.Login(provider_id="other", provider_api_key="k2"))
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert data["good"]["new_field"] == 1
    assert data["good"]["provider_api_key"] == "k"


def test_bad_headers_table_is_quarantined(store):
    (store / "logins.toml").write_text(
        "[probe]\nprovider_id = \"probe\"\nprovider_headers = \"not a table\"\n",
        encoding="utf-8",
    )
    assert "probe" not in logins.load_logins()


def test_remove_login_of_a_quarantined_section_leaves_it_in_place(store):
    # remove_login works on usable logins; a quarantined table is not one of
    # them, so it reports "did not exist" and the bytes stay for the human.
    (store / "logins.toml").write_text("[probe]\nprovider_id = 5\n", encoding="utf-8")
    assert logins.remove_login("probe") is False
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert data == {"probe": {"provider_id": 5}}


def test_non_table_top_level_value_is_quarantined(store):
    (store / "logins.toml").write_text(
        "stray = 1\n[good]\nprovider_id = \"good\"\nprovider_api_key = \"k\"\n",
        encoding="utf-8",
    )
    loaded = logins.load_logins()
    assert list(loaded) == ["good"]
    logins.save_login(logins.Login(provider_id="other", provider_api_key="k2"))
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert data["stray"] == 1


def test_quarantine_does_not_outlive_a_deleted_file(store):
    # Load a bad section, delete the file, save a new login — the deleted
    # bad section must not come back from a cache.
    (store / "logins.toml").write_text("[bad]\nprovider_id = 5\n", encoding="utf-8")
    logins.load_logins()
    (store / "logins.toml").unlink()
    logins.save_login(logins.Login(provider_id="new", provider_api_key="k"))
    data = tomllib.loads((store / "logins.toml").read_text(encoding="utf-8"))
    assert set(data) == {"new"}


def test_quarantine_does_not_leak_into_another_store(tmp_path: Path):
    # A config-dir switch must not carry A's quarantined section or A's
    # unknown fields into B.
    store_a, store_b = tmp_path / "a", tmp_path / "b"
    store_a.mkdir()
    (store_a / "logins.toml").write_text(
        "[bad]\nprovider_id = 5\n[good]\nprovider_id = \"good\"\nprovider_api_key = \"k\"\nfuture = 1\n",
        encoding="utf-8",
    )
    try:
        logins.set_config_dir(store_a)
        assert list(logins.load_logins()) == ["good"]
        logins.set_config_dir(store_b)
        assert logins.load_logins() == {}
        logins.save_login(logins.Login(provider_id="good", provider_api_key="k2"))
        logins.save_login(logins.Login(provider_id="new", provider_api_key="k"))
        data = tomllib.loads((store_b / "logins.toml").read_text(encoding="utf-8"))
        assert set(data) == {"good", "new"}
        assert data["good"] == {"provider_id": "good", "provider_api_key": "k2"}
        # And A is untouched.
        data_a = tomllib.loads((store_a / "logins.toml").read_text(encoding="utf-8"))
        assert data_a["bad"] == {"provider_id": 5} and data_a["good"]["future"] == 1
    finally:
        logins.set_config_dir(paths.login_store_dir())


def test_a_thread_that_looks_while_another_reads_the_store_sees_the_logins(monkeypatch):
    logins.save_login(logins.Login("alpha", provider_api_key="k"))
    assert "alpha" in logins.load_logins()
    seen, load = [], logins.tomllib.load

    def slow(file):
        seen.append(set(logins._loaded.logins))
        return load(file)

    monkeypatch.setattr(logins.tomllib, "load", slow)
    logins.update_login("alpha", lambda login: login)
    assert seen and all("alpha" in names for names in seen)
