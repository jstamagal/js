from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from js import config, model_catalog, model_metadata, paths, providers, settings


@pytest.mark.parametrize("model_name,expected", [
    ("gpt-5.99", False),
    ("gpt-5-mini", False),
    ("gpt-50", False),
    ("gpt-5:cloud", True),
    ("gpt-5", True),
])
def test_model_version_is_not_a_wrapper_suffix(monkeypatch, model_name, expected):
    rows = (model_catalog.ModelRow("openai", "gpt-5", 400_000, 128_000, None),)
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _model_id: None)
    model_metadata.reset_caches()
    limits = model_metadata.lookup_limits(model_name, "omp")
    assert (limits is not None and limits.model_id == "gpt-5") is expected


class _FakeModel:
    def __init__(self, provider_id: str, model_id: str, context: int | None, output: int | None, input_: int | None = None):
        self.provider_id = provider_id
        self.id = model_id
        self.limits = SimpleNamespace(context=context, output=output, input=input_)


def _write_metadata_db(path: Path, *, generated_at: str, source: str = "https://models.dev/api.json") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE model_release_dates (full_id TEXT PRIMARY KEY, release_date TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO metadata (key, value) VALUES (?, ?)",
        [
            ("source", source),
            ("generated_at", generated_at),
            ("provider_count", "140"),
            ("model_count", "5142"),
        ],
    )
    conn.commit()
    conn.close()


def test_lookup_limits_prefers_exact_provider_match(monkeypatch):
    monkeypatch.setattr(model_metadata, "_rows", lambda word: ())
    model_metadata.reset_caches()

    def fake_get_model_by_id(model_id: str):
        if model_id == "deepseek:deepseek-v4-flash":
            return _FakeModel("deepseek", "deepseek-v4-flash", 1_000_000, 384_000)
        return None

    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", fake_get_model_by_id)

    limits = model_metadata.lookup_limits("deepseek-v4-flash", "deepseek")

    assert limits is not None
    assert limits.provider_id == "deepseek"
    assert limits.context_window == 1_000_000
    assert limits.max_output_tokens == 384_000


def test_output_cap_uses_the_explicit_servers_slashy_model_id():
    from js import logins

    logins.cache_models(
        "ollama", ["openai/gpt-5"],
        metadata={"openai/gpt-5": logins.ModelCacheMetadata(max_output_tokens=1024)},
    )

    assert model_metadata.resolve_max_output("openai/gpt-5", "ollama") == 1024


def test_lookup_limits_pattern_match_rejects_sibling_but_keeps_wrapper(monkeypatch):
    """The bidirectional substring fallback let a shorter catalog id (gpt-5) bleed
    into a longer, genuinely-distinct sibling request (gpt-5-mini-2026) since '-'
    is not alnum. The fix requires the wrapper boundary to not be '-' either, so
    only a true wrapper suffix like ':cloud' still inherits the base model."""
    rows = (
        model_catalog.ModelRow("openai", "gpt-5", 400_000, 128_000, None),
        model_catalog.ModelRow("deepseek", "deepseek-v4-pro", 1_000_000, 384_000, None),
    )
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _model_id: None)
    model_metadata.reset_caches()

    assert model_metadata.lookup_limits("gpt-5-mini-2026", "openai") is None

    limits = model_metadata.lookup_limits("deepseek-v4-pro:cloud", "omp")
    assert limits is not None
    assert limits.model_id == "deepseek-v4-pro"
    assert limits.context_window == 1_000_000
    assert limits.max_output_tokens == 384_000


def _stale_bundle(monkeypatch, tmp_path: Path, new_time: datetime):
    """A bundled catalog five days old, no catalog of js's own, and a
    download that writes one generated at ``new_time``."""
    bundled = tmp_path / "bundled.sqlite"
    custom = tmp_path / "custom.sqlite"
    status_path = tmp_path / "status.json"
    _write_metadata_db(bundled, generated_at=(datetime.now(tz=UTC) - timedelta(days=5)).isoformat())
    monkeypatch.delenv("MODELDOTDEV_DATABASE_PATH", raising=False)
    monkeypatch.setattr(model_catalog, "bundled_db_path", lambda: bundled)
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: custom)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: status_path)
    monkeypatch.setattr(model_catalog, "_claim_path", lambda: tmp_path / "refresh.claim")

    def fake_generate_database(*, output: Path, source: str = model_catalog.modelsdotdev_sync.API_URL):
        staged = output.with_suffix(".tmp")
        _write_metadata_db(staged, generated_at=new_time.isoformat(), source=source)
        staged.replace(output)

    monkeypatch.setattr(model_catalog, "_generate_database", fake_generate_database)
    return bundled, custom, status_path


def test_a_stale_catalog_is_used_as_it_is_while_one_refresher_is_started(monkeypatch, tmp_path: Path):
    bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, datetime.now(tz=UTC))
    started: list[float] = []
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda _module, age_max: started.append(age_max))

    statuses = [model_metadata.ensure_fresh_catalog() for _ in range(3)]
    model_metadata._checked.clear()
    statuses.append(model_metadata.ensure_fresh_catalog())

    assert all(status is not None and status.db_path == bundled for status in statuses)
    assert not custom.exists()
    assert len(started) == 1
    assert os.environ["MODELDOTDEV_DATABASE_PATH"] == str(bundled)


def test_the_refresher_writes_the_catalog_and_lookups_then_read_it(monkeypatch, tmp_path: Path):
    new_time = datetime.now(tz=UTC)
    bundled, custom, status_path = _stale_bundle(monkeypatch, tmp_path, new_time)
    assert model_metadata.ensure_fresh_catalog().db_path == bundled
    dropped: list[bool] = []
    monkeypatch.setattr(model_metadata, "reset_caches", lambda: dropped.append(True))

    assert model_catalog.refresh_if_older(8 * 3600) is True
    assert model_catalog.refresh_if_older(8 * 3600) is False
    status = model_metadata.ensure_fresh_catalog()

    assert status is not None and status.db_path == custom
    assert status.generated_at == new_time
    assert os.environ["MODELDOTDEV_DATABASE_PATH"] == str(custom)
    assert json.loads(status_path.read_text(encoding="utf-8"))["refreshed_at"] is not None
    assert dropped


@pytest.mark.parametrize("lookup_kind", ["image", "price"])
def test_a_cached_lookup_sees_the_new_catalog_on_its_next_call(monkeypatch, tmp_path, lookup_kind):
    now = datetime.now(tz=UTC)
    _bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, now)
    model_metadata.reset_caches()
    started = []
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda _module, age_max: started.append(age_max))

    def using_custom_db():
        return os.environ["MODELDOTDEV_DATABASE_PATH"] == str(custom)

    def rows(word):
        return (model_catalog.ModelRow("openai", "test-model", 1000, 100, None,
                                         image_input=using_custom_db()),)

    def exact_model(name):
        assert name == "openai:test-model"
        return SimpleNamespace(cost=[SimpleNamespace(input=2 if using_custom_db() else 1, min_context=0)])

    # Simulate the SDK reading whichever database the lookup has activated.
    monkeypatch.setattr(model_catalog, "rows", rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", exact_model)

    def lookup():
        if lookup_kind == "image":
            return model_metadata.accepts_image_input("test-model")
        return model_metadata.model_prices("test-model", "openai")[0].input

    old, new = (False, True) if lookup_kind == "image" else (1, 2)

    assert lookup() == old
    assert len(started) == 1
    # A separate process replaces the database without clearing our caches.
    _write_metadata_db(custom, generated_at=now.isoformat())
    assert lookup() == new


def test_the_worker_repairs_a_recent_catalog_without_release_dates(monkeypatch, tmp_path):
    now = datetime.now(tz=UTC)
    _bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, now)
    _write_metadata_db(custom, generated_at=now.isoformat())
    with closing(sqlite3.connect(custom)) as connection, connection:
        connection.execute("DROP TABLE model_release_dates")
    model_catalog.record_refreshed(custom, refreshed_at=now)
    started = []
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda _module, age_max: started.append(age_max))

    assert model_metadata.ensure_fresh_catalog().db_path == custom
    assert len(started) == 1
    assert model_catalog.refresh_if_older(started[0])
    assert not model_catalog.catalog_is_stale(model_catalog.current_catalog_status(), 8 * 3600)


@pytest.mark.parametrize("lookup_kind", ["image", "price"])
def test_an_overlapping_lookup_cant_cache_old_data_in_the_new_catalog(monkeypatch, tmp_path, lookup_kind):
    now = datetime.now(tz=UTC)
    _bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, now)
    old_time = now - timedelta(days=1)
    _write_metadata_db(custom, generated_at=old_time.isoformat())
    model_metadata.reset_caches()
    old_read, finish_old_read = Event(), Event()

    def read_model():
        path = Path(os.environ["MODELDOTDEV_DATABASE_PATH"])
        new_catalog = model_catalog._status_from_db(path).generated_at == now
        if not new_catalog:
            old_read.set()
            assert finish_old_read.wait(5)
        return SimpleNamespace(
            image_input=new_catalog, cost=[SimpleNamespace(input=2 if new_catalog else 1, min_context=0)],
        )

    monkeypatch.setattr(model_catalog, "rows", lambda word: (
        model_catalog.ModelRow("openai", "test-model", 1000, 100, None, image_input=read_model().image_input),))
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _name: read_model())

    def lookup():
        if lookup_kind == "image":
            return model_metadata.accepts_image_input("test-model")
        return model_metadata.model_prices("test-model", "openai")[0].input

    assert model_metadata.ensure_fresh_catalog().generated_at == old_time
    old, new = (False, True) if lookup_kind == "image" else (1, 2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(lookup)
        try:
            assert old_read.wait(5)
            replacement = custom.with_suffix(".tmp")
            _write_metadata_db(replacement, generated_at=now.isoformat())
            replacement.replace(custom)
            assert model_metadata.ensure_fresh_catalog().generated_at == now
        finally:
            finish_old_read.set()
        # A price lookup reads the catalog's rows, then the chosen row's price
        # from whichever catalog is in place by then: either answer is fine
        # for the lookup in flight, so long as the new catalog's is not old.
        assert pending.result() in ((old,) if lookup_kind == "image" else (old, new))
    assert lookup() == new


def test_concurrent_launchers_share_one_refresh_claim(monkeypatch, tmp_path):
    claim = tmp_path / "refresh.claim"
    monkeypatch.setattr(model_catalog, "_claim_path", lambda: claim)
    started = []
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda _module, age_max: started.append(age_max))
    first_touch, proceed = Event(), Event()
    touch = Path.touch

    def paused_touch(path, *args, **kwargs):
        if path == claim and not first_touch.is_set():
            first_touch.set()
            assert proceed.wait(5)
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", paused_touch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(model_catalog.refresh_in_background, 8 * 3600)
        try:
            assert first_touch.wait(5)
            assert not model_catalog.refresh_in_background(8 * 3600)
        finally:
            proceed.set()
        assert first.result()
    assert len(started) == 1


def test_a_refresher_that_finds_another_at_work_leaves_it_to_it(monkeypatch, tmp_path: Path):
    import fcntl

    _bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, datetime.now(tz=UTC))
    with open(tmp_path / "refresh.claim", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert model_catalog.refresh_if_older(8 * 3600) is False
    assert not custom.exists()


def test_ensure_fresh_catalog_keeps_recent_custom_db_without_refresh(monkeypatch, tmp_path: Path):
    recent = datetime.now(tz=UTC) - timedelta(hours=4)
    custom = tmp_path / "custom.sqlite"
    status_path = tmp_path / "status.json"
    _write_metadata_db(custom, generated_at=recent.isoformat())
    status_path.write_text(
        json.dumps(
            {
                "version": 1,
                "db_path": str(custom),
                "generated_at": recent.isoformat(),
                "refreshed_at": recent.isoformat(),
                "source": "https://models.dev/api.json",
                "provider_count": 140,
                "model_count": 5142,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("MODELDOTDEV_DATABASE_PATH", raising=False)
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: custom)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: status_path)
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda *_: pytest.fail("should not refresh"))

    status = model_metadata.ensure_fresh_catalog()

    assert status is not None
    assert status.db_path == custom
    assert status.generated_at == recent
    assert os.environ["MODELDOTDEV_DATABASE_PATH"] == str(custom)


def test_a_failed_download_leaves_the_catalog_in_use_and_a_forced_refresh_raises(monkeypatch, tmp_path: Path):
    _bundled, custom, _status_path = _stale_bundle(monkeypatch, tmp_path, datetime.now(tz=UTC))

    def fail_refresh(**_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(model_catalog, "_generate_database", fail_refresh)
    with pytest.raises(OSError):
        model_catalog.refresh_if_older(8 * 3600)
    with pytest.raises(OSError):
        model_metadata.refresh_catalog()
    assert not custom.exists()
    assert model_metadata.ensure_fresh_catalog() is not None


def test_catalog_refresh_retains_release_dates(monkeypatch, tmp_path):
    payload = {
        "maker": {
            "id": "maker", "name": "Maker", "npm": "@ai-sdk/openai-compatible",
            "doc": "https://example.test", "env": [],
            "models": {
                "model-v2": {
                    "id": "model-v2", "name": "Model V2", "family": "model",
                    "release_date": "2026-05-01", "attachment": False,
                    "reasoning": True, "tool_call": True, "open_weights": False,
                    "limit": {"context": 1000000, "output": 32000},
                    "modalities": {"input": ["text"], "output": ["text"]},
                },
            },
        },
    }
    path = tmp_path / "catalog.sqlite"
    monkeypatch.setattr(model_catalog.modelsdotdev_sync, "_load_providers", lambda source: payload)
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: path)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: tmp_path / "status.json")
    model_metadata.refresh_catalog()
    with sqlite3.connect(path) as connection:
        assert dict(connection.execute("SELECT full_id, release_date FROM model_release_dates")) == {
            "maker:model-v2": "2026-05-01"
        }
        assert connection.execute("SELECT limit_context FROM models").fetchone() == (1000000,)


def test_routed_latest_uses_family_release_date_and_preserves_variants(monkeypatch):
    from js.model_catalog import ModelRow

    rows = (
        ModelRow("openai", "gpt-5.6-sol", 1050000, 128000, None, "gpt-sol", "2026-07-09"),
        ModelRow("upstage", "solar-pro4", 524288, 32000, None, "solar-pro", "2026-09-01"),
        ModelRow("anthropic", "claude-opus-5", 1000000, 128000, None, "claude-opus", "2026-07-24"),
        ModelRow("router", "claude-opus-5-fast", 1000000, 128000, None, "claude-opus", "2026-08-01"),
        ModelRow("xai", "grok-4-0709", 256000, 32000, None, "grok", "2025-07-09"),
        ModelRow("xai", "grok-4.6", 500000, 128000, None, "grok", "2026-08-12"),
        ModelRow("minimax", "minimax-m27", 198000, 32000, None, "minimax", "2026-03-18"),
        ModelRow("minimax", "minimax-m3", 1048576, 128000, None, "minimax", "2026-06-01"),
        ModelRow("alibaba", "qwen3.8-max", 1000000, 32000, None, "qwen", "2026-08-03"),
        ModelRow("alibaba", "qwen3.8-flash", 1000000, 32000, None, "qwen", "2026-08-26"),
    )
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _: None)
    model_metadata.reset_caches()
    expected = {
        "cpa/sol-latest-high": "gpt-5.6-sol",
        "claude-opus-latest-max": "claude-opus-5",
        "grok-latest-off": "grok-4.6",
        "minimax-latest": "minimax-m3",
        "qwen-max-latest": "qwen3.8-max",
        "qwen-flash-latest": "qwen3.8-flash",
        "nim/gpt-5.6-sol": "gpt-5.6-sol",
        "grok-4-0709": "grok-4-0709",
    }
    for request, target in expected.items():
        result = model_metadata.lookup_limits(request, "cpa")
        assert result is not None, request
        assert result.model_id == target


def test_routed_catalog_prefers_issuer_limits(monkeypatch):
    rows = (
        model_catalog.ModelRow("router", "gpt-5.6-sol", 128000, 32000, None, "gpt-sol", "2026-07-09"),
        model_catalog.ModelRow("openai", "gpt-5.6-sol", 1050000, 128000, None, "gpt-sol", "2026-07-09"),
    )
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _: None)
    model_metadata.reset_caches()
    result = model_metadata.lookup_limits("omni/gpt-5.6-sol", "cpa")
    assert result.provider_id == "openai"
    assert result.context_window == 1050000


def test_a_pinned_latest_id_takes_its_own_catalog_row(monkeypatch):
    """The exact provider lookup was skipped for every `-latest`
    id, so openai's real gpt-5.2-chat-latest (128k) fell through to routing."""
    from types import SimpleNamespace

    seen = []

    def by_id(key):
        seen.append(key)
        if key == "openai:gpt-5.2-chat-latest":
            return SimpleNamespace(provider_id="openai", id="gpt-5.2-chat-latest",
                                   limits=SimpleNamespace(context=128000, output=16384, input=None))
        return None

    rows = (model_catalog.ModelRow("abacus", "gpt-5.2-chat-latest", 400000, 32000, None,
                                     "gpt-5.2-chat-latest", "2026-01-01"),)
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", by_id)
    model_metadata.reset_caches()
    result = model_metadata.lookup_limits("gpt-5.2-chat-latest", "openai")
    assert (result.provider_id, result.context_window) == ("openai", 128000)
    assert "openai:gpt-5.2-chat-latest" in seen


def test_a_command_that_loads_no_config_leaves_a_stale_catalog_alone_with_auto_refresh_off(monkeypatch, tmp_path):
    """`js --list-providers` reads the catalog without `config.from_env`."""
    settings_file = paths.global_settings_file()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text('{"MODEL_CATALOG_AUTO_REFRESH": false}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr(model_catalog, "catalog_is_stale", lambda *_: True)
    monkeypatch.setattr(model_catalog, "refresh_in_background", lambda *args, **_: started.append(args))
    model_metadata.ensure_fresh_catalog()
    assert started == []


def test_a_provider_in_the_settings_is_checked_in_one_reading_of_them(monkeypatch, tmp_path):
    """The check opens the catalog, which asks for settings: `--extra PROVIDER=nope` read them for ever."""
    settings_file = paths.global_settings_file()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text('{"PROVIDER": "moonshotai"}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(providers, "_dynamic", None)
    reads, run_settings = [], config.run_settings

    def counted(**kwargs):
        reads.append(1)
        assert len(reads) < 4  # the catalog's reader swallows this, which ends the loop
        return run_settings(**kwargs)

    monkeypatch.setattr(config, "run_settings", counted)
    assert settings.live_value("PROVIDER") == "moonshotai"
    assert reads == [1]


def test_the_catalog_check_is_reused_until_its_files_change(monkeypatch, tmp_path: Path):
    custom, status_path = tmp_path / "models.db", tmp_path / "status.json"
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: custom)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: status_path)
    model_metadata.reset_caches()
    checks = []
    monkeypatch.setattr(model_catalog, "current_catalog_status", lambda: checks.append(1))

    model_metadata.ensure_fresh_catalog()
    model_metadata.ensure_fresh_catalog()
    assert checks == [1]
    status_path.write_text("{}")
    model_metadata.ensure_fresh_catalog()
    assert checks == [1, 1]


def test_rows_are_read_by_a_word_of_the_id_or_family_with_date_and_image(monkeypatch, tmp_path):
    def model(name, family, inputs):
        return {"id": name, "name": name, "family": family, "release_date": "2026-05-01",
                "attachment": False, "reasoning": True, "tool_call": True, "open_weights": False,
                "limit": {"context": 1000, "output": 100}, "modalities": {"input": inputs, "output": ["text"]}}

    payload = {"maker": {"id": "maker", "name": "Maker", "npm": "x", "doc": "https://example.test", "env": [],
                         "models": {name: model(name, *rest) for name, *rest in (
                             ("Alpha-1", "one", ["text", "image"]), ("beta-2", "alpha", ["text"]), ("gamma", "g", ["text"]))}}}
    monkeypatch.setattr(model_catalog.modelsdotdev_sync, "_load_providers", lambda source: payload)
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: tmp_path / "catalog.sqlite")
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: tmp_path / "status.json")
    model_metadata.refresh_catalog()
    assert [(row.model_id, bool(row.image_input), row.release_date) for row in model_catalog.rows("alpha")] == [
        ("Alpha-1", True, "2026-05-01"), ("beta-2", False, "2026-05-01")]
    assert len(model_catalog.rows()) == 3


def test_a_catalog_damaged_while_js_runs_falls_back_to_the_bundled_one(monkeypatch, tmp_path):
    """js-st16: no lookup of a turn raises because the catalog file is broken."""
    own = tmp_path / "own.sqlite"
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: own)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: tmp_path / "status.json")
    own.write_bytes(model_catalog.bundled_db_path().read_bytes())
    model_metadata.reset_caches()
    known = model_metadata.context_window("gpt-5", "openai")
    assert known

    own.write_bytes(b"not a database" * 100)

    assert model_metadata.context_window("gpt-5", "openai") == known
    assert model_metadata.context_window("cpa/gpt-5-high", "cpa") == known
    assert model_metadata.accepts_image_input("gpt-5") is True
    assert model_metadata.model_prices("gpt-5", "openai")
