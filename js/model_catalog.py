"""The models.dev catalog file: which SQLite database js reads model rows
from, how old it is, and its download.

js keeps its own copy under the home's `var/cache/modelsdotdev/`; the one in
the installed package is only the seed. `python -m js.model_catalog AGE_MAX`
downloads a new copy unless it was checked within AGE_MAX seconds;
`refresh_in_background` starts that detached, and it prints nothing. What a
model's rows say is `model_metadata`'s to work out.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from modelsdotdev._internal import data as modelsdotdev_data, sync as modelsdotdev_sync

from . import oslock, paths

_STATUS_VERSION = 1
# Seconds a background refresh has to itself before another may be started.
REFRESH_CLAIM_S = 300.0


class ModelRow(NamedTuple):
    provider_id: str
    model_id: str
    context_window: int | None
    max_output_tokens: int | None
    max_input_tokens: int | None
    family: str | None = None
    release_date: str | None = None
    image_input: bool = False


@dataclass(frozen=True)
class CatalogStatus:
    db_path: Path
    generated_at: datetime | None
    refreshed_at: datetime | None
    source: str | None
    provider_count: int | None
    model_count: int | None

    @property
    def checked_at(self) -> datetime | None:
        return self.refreshed_at or self.generated_at


def bundled_db_path() -> Path:
    return modelsdotdev_data.DB_PATH


def _connect(path: Path) -> contextlib.closing[sqlite3.Connection]:
    """``path`` opened read-only, so a database that is gone is not created."""
    # The three characters SQLite reads in a file URI; `Path.as_uri` loads urllib's web client.
    name = os.fsencode(path.resolve()).replace(b"%", b"%25").replace(b"?", b"%3f").replace(b"#", b"%23")
    return contextlib.closing(sqlite3.connect(b"file://" + name + b"?mode=ro", uri=True))


def _has_release_dates(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_release_dates'"
    ).fetchone() is not None


def rows(word: str = "") -> tuple[ModelRow, ...]:
    """The rows of the catalog in use whose model id or family contains
    ``word`` (ASCII case aside), every row without one, by `provider:model`."""
    with _connect(modelsdotdev_data._database_path()) as connection:
        released = "NULL"
        if _has_release_dates(connection):
            released = "(SELECT release_date FROM model_release_dates d WHERE d.full_id = models.full_id)"
        found = connection.execute(
            f"""SELECT provider_id, id, limit_context, limit_output, limit_input, family, {released},
                       EXISTS (SELECT 1 FROM model_modalities
                               WHERE model_full_id = full_id AND direction = 'input' AND value = 'image')
                FROM models WHERE id LIKE ?1 OR family LIKE ?1 ORDER BY full_id""",
            (f"%{word}%",),
        )
        return tuple(map(ModelRow._make, found))


def _parse_dt(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _status_from_db(path: Path, *, refreshed_at: datetime | None = None) -> CatalogStatus | None:
    try:
        with _connect(path) as connection:
            metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        counts = [int(metadata[key]) if metadata.get(key) else None for key in ("provider_count", "model_count")]
    except (sqlite3.Error, ValueError):
        return None
    if not metadata:
        return None
    return CatalogStatus(path, _parse_dt(metadata.get("generated_at")), refreshed_at, metadata.get("source"), *counts)


def _refreshed_at(db_path: Path) -> datetime | None:
    """When the status file says the catalog at ``db_path`` was refreshed."""
    try:
        data = json.loads(paths.model_catalog_status_path().read_text(encoding="utf-8"))
        if data["version"] == _STATUS_VERSION and data["db_path"] == str(db_path):
            return _parse_dt(data["refreshed_at"])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def current_catalog_status() -> CatalogStatus | None:
    own = paths.model_catalog_db_path()
    if own.is_file():
        return _status_from_db(own, refreshed_at=_refreshed_at(own))
    return _status_from_db(bundled_db_path())


def catalog_is_stale(status: CatalogStatus | None, age_max: float, *, now: datetime | None = None) -> bool:
    """Whether the catalog was checked ``age_max`` seconds ago or longer, or
    lacks the release dates js adds to a download."""
    if status is None or status.checked_at is None:
        return True
    if (now or datetime.now(tz=UTC)) - status.checked_at >= timedelta(seconds=age_max):
        return True
    try:
        with _connect(status.db_path) as connection:
            return not _has_release_dates(connection)
    except sqlite3.Error:
        return True


def activate(path: Path) -> None:
    """Read the catalog at ``path`` from now on, the models.dev package too."""
    os.environ[modelsdotdev_data.DATABASE_PATH_ENV] = str(path)


def _keep_long_prompt_prices(cost: dict[str, Any]) -> None:
    """Spell the prices of long prompts, which models.dev lists under `tiers`,
    as the `context_over_N` keys the models.dev package reads."""
    if not cost.get("tiers"):
        return
    for key in [key for key in cost if key.startswith("context_over_")]:
        del cost[key]
    cost.update({f"context_over_{tier['tier']['size']}": tier for tier in cost["tiers"]
                 if tier["tier"]["type"] == "context"})


def _generate_database(*, output: Path) -> None:
    """Keep release dates from the same upstream payload as the limits."""
    payload = modelsdotdev_sync._load_providers(modelsdotdev_sync.API_URL)
    for info in payload.values():
        for data in info["models"].values():
            _keep_long_prompt_prices(data.get("cost") or {})
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=f".{output.name}.") as staging_dir:
        staged = Path(staging_dir) / output.name
        modelsdotdev_sync._write_database(payload, staged, modelsdotdev_sync.API_URL)
        with contextlib.closing(sqlite3.connect(staged)) as connection:
            connection.execute(
                "CREATE TABLE model_release_dates (full_id TEXT PRIMARY KEY, release_date TEXT NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO model_release_dates VALUES (?, ?)",
                [(f"{provider}:{model}", data["release_date"])
                 for provider, info in payload.items()
                 for model, data in info["models"].items()
                 if data.get("release_date")],
            )
            connection.commit()
        os.replace(staged, output)


def download() -> CatalogStatus:
    """Download the catalog now into js's own copy; raises when that fails."""
    output = paths.model_catalog_db_path()
    _generate_database(output=output)
    return record_refreshed(output)


def record_refreshed(db_path: Path, *, refreshed_at: datetime | None = None) -> CatalogStatus:
    """Write the status file that records the catalog at ``db_path`` as
    refreshed at ``refreshed_at`` (now by default), and return that status."""
    status = _status_from_db(db_path, refreshed_at=refreshed_at or datetime.now(tz=UTC))
    if status is None:
        raise RuntimeError(f"refreshed models.dev catalog missing metadata: {db_path}")
    path = paths.model_catalog_status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": _STATUS_VERSION,
        "db_path": str(db_path),
        "generated_at": None if status.generated_at is None else status.generated_at.isoformat(),
        "refreshed_at": status.refreshed_at.isoformat(),
        "source": status.source,
        "provider_count": status.provider_count,
        "model_count": status.model_count,
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return status


def _claim_path() -> Path:
    return paths.model_catalog_dir() / "refresh.claim"


def refresh_in_background(age_max: float, module: str = "js.model_catalog", claim: Path | None = None) -> bool:
    """Start `python -m MODULE AGE_MAX` detached from this process, unless one
    was started in the last REFRESH_CLAIM_S, which the file ``claim`` says. It
    outlives a short run, and says nothing. True when it started one."""
    claim = claim or _claim_path()
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
        # Launchers arbitrate on the directory. The worker can acquire its
        # download lock on the claim file as soon as it starts.
        with oslock.held(claim.parent, oslock.EXCLUSIVE, wait=False):
            if claim.exists() and time.time() - claim.stat().st_mtime < REFRESH_CLAIM_S:
                return False
            claim.touch()
            _start_refresher(module, age_max)
    except OSError:
        return False
    return True


def _start_refresher(module: str, age_max: float) -> None:
    subprocess.Popen(
        [sys.executable, "-P", "-m", module, str(age_max)],
        env={**os.environ, "JS_HOME": str(paths.home())}, cwd=str(paths.home()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def refresh_if_older(age_max: float) -> bool:
    """Download the catalog unless js's own copy was checked within
    ``age_max`` seconds or another process is downloading it now. True when
    it did."""
    claim = _claim_path()
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.touch()
    try:
        with oslock.held(claim, oslock.EXCLUSIVE, wait=False):
            current = current_catalog_status()
            if (current is not None and current.db_path == paths.model_catalog_db_path()
                    and not catalog_is_stale(current, age_max)):
                return False
            download()
            return True
    except oslock.Busy:
        return False


def main(argv: list[str]) -> int:
    paths.configure_home()
    try:
        refresh_if_older(float(argv[0]))
    except Exception:  # noqa: BLE001 - nobody is listening; the next stale check starts another
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
