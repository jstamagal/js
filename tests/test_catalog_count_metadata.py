"""Corrupt catalog count metadata is stale rather than a startup exception."""

import sqlite3
from pathlib import Path

import pytest

from js import model_catalog, paths


def catalog(path: Path, counts: dict[str, str]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany("INSERT INTO metadata VALUES (?, ?)", {
            "source": "test",
            **counts,
        }.items())


@pytest.mark.parametrize("key", ["provider_count", "model_count"])
@pytest.mark.parametrize("value", ["broken", "NaN", "Infinity", "1.5"])
@pytest.mark.parametrize("custom", [False, True])
def test_corrupt_catalog_counts_are_stale(tmp_path, monkeypatch, key, value, custom):
    path = tmp_path / "catalog.db"
    catalog(path, {"provider_count": "140", "model_count": "9000", key: value})
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: path if custom else tmp_path / "absent.db")
    monkeypatch.setattr(model_catalog, "bundled_db_path", lambda: path)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: tmp_path / "absent.json")

    status = model_catalog.current_catalog_status()
    assert status is None
    assert model_catalog.catalog_is_stale(status, 8 * 3600)


@pytest.mark.parametrize("counts,expected", [
    ({"provider_count": "140", "model_count": "9000"}, (140, 9000)),
    ({"provider_count": " 140 ", "model_count": " 9000 "}, (140, 9000)),
    ({"provider_count": "", "model_count": ""}, (None, None)),
    ({}, (None, None)),
])
def test_valid_or_optional_counts_keep_catalog_status(tmp_path, monkeypatch, counts, expected):
    path = tmp_path / "catalog.db"
    catalog(path, counts)
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: path)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: tmp_path / "absent.json")
    status = model_catalog.current_catalog_status()
    assert status is not None
    assert (status.provider_count, status.model_count) == expected
    assert status.db_path == path


def test_a_download_keeps_the_prices_of_long_prompts(tmp_path, monkeypatch):
    """models.dev lists them under `tiers`; a row may repeat one in the older `context_over_N`."""
    long = {"input": 0.5, "output": 2.5, "cache_read": 0.05, "tier": {"type": "context", "size": 100_000}}
    longer = {"input": 0.9, "output": 4.5, "tier": {"type": "context", "size": 200_000}}

    def model(name, cost):
        return {"id": name, "name": name, "attachment": False, "reasoning": False, "tool_call": True,
                "open_weights": False, "release_date": "2026-01-01", "last_updated": "2026-01-01",
                "modalities": {"input": ["text"], "output": ["text"]}, "limit": {"context": 1_000_000, "output": 8_192},
                "cost": cost}

    rows = {"new": {"input": 0.1, "output": 0.5, "tiers": [long, longer]},
            "both": {"input": 0.1, "output": 0.5, "tiers": [longer], "context_over_200k": {"input": 0.9, "output": 4.5}},
            "old": {"input": 0.1, "output": 0.5, "context_over_200k": {"input": 0.9, "output": 4.5}},
            "flat": {"input": 0.1, "output": 0.5}}
    monkeypatch.setattr(model_catalog.modelsdotdev_sync, "_load_providers", lambda source: {
        "maker": {"id": "maker", "name": "Maker", "env": [], "npm": "@ai-sdk/anthropic", "doc": "https://example.test",
                  "models": {name: model(name, cost) for name, cost in rows.items()}}})
    target = tmp_path / "catalog.sqlite"
    model_catalog._generate_database(output=target)
    model_catalog.activate(target)

    def prices(name):
        return [(tier.min_context, tier.input) for tier in model_catalog.modelsdotdev_data.get_model_by_id(f"maker:{name}").cost]

    assert prices("new") == [(0, 0.1), (100_000, 0.5), (200_000, 0.9)]
    assert prices("both") == prices("old") == [(0, 0.1), (200_000, 0.9)]
    assert prices("flat") == [(0, 0.1)]
