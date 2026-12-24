"""opencode-go's own price list, for the time-of-day multipliers it charges.

opencode-go's models endpoint (`GET <base>/models`, no key needed) gives each
model a `cost` block, and some a `multipliers` list: rules that scale a
call's price by `factor` when the call's UTC time matches their `when`
(DeepSeek's models cost x2 on weekday peak hours). The owner's monthly
allowance there is counted in these dollars, so a call that went through
opencode-go (its login under any name, or cpa's `opencode-go/` and `go/`
routes) is charged the factor in force at the call's own time.

The list is kept under ~/.js/var/cache/opencode-go/ the way the models.dev
catalog is: older than MODEL_CATALOG_AGE_MAX, and with
MODEL_CATALOG_AUTO_REFRESH on, a detached process (`python -m
js.opencode_go_prices AGE_MAX`) downloads a new one while the old one is used.
With no list at all (js ships none, as it ships a models.dev seed) the same
process fetches the first one whatever MODEL_CATALOG_AUTO_REFRESH says, and
`js --refresh-model-catalog` (`/model refresh`) fetches it now.
Nothing is fetched unless an opencode-go login exists or a call went through
opencode-go. Where a call's base price comes from is `model_metadata`'s
business; this only multiplies it.

The rule grammar: `when` holds when every key of it holds; `utc_days.in`
lists three-letter day names; `utc_hours` compares the time of day with
`gte`, `gt`, `lt`, `lte` against `HH:MM`; `all` and `any` take lists of
conditions and nest. A rule with a key or operator not in that grammar, or
no positive `factor`, does not apply. Every rule that applies multiplies.
"""

from __future__ import annotations

import json
import operator
import os
import subprocess
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

import httpx2

from . import atomic, model_matching, paths, providers, request_params

_CACHE_VERSION = 1
FETCH_TIMEOUT_S = 30.0
# Seconds a background refresh has to itself.
REFRESH_CLAIM_S = 300.0
# The route segments that name opencode-go in a proxy's model id
# (`cpa/opencode-go/deepseek-v4.1-flash`, `cpa/go/deepseek-v4.1-flash`).
ROUTE_SEGMENTS = frozenset({*request_params.OPENCODE_GO_PROVIDERS, "go"})
# Each name of a UTC day, whole or three letters -> its `weekday`.
_DAYS = {name: number for number, day in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")) for name in (day, day[:3])}
_COMPARE = {"gte": operator.ge, "gt": operator.gt, "lt": operator.lt, "lte": operator.le}
# The download; offline tests replace it.
_http_get = httpx2.get

_read: tuple = (None, {})   # (file stamp, content) of the last read of the cache


def models_url() -> str:
    provider = providers.get_provider("opencode-go")
    base = provider.default_base_url if provider is not None else None
    return f"{(base or 'https://opencode.ai/zen/go/v1').rstrip('/')}/models"


def cache_dir() -> Path:
    return paths.cache_root() / "opencode-go"


def cache_path() -> Path:
    return cache_dir() / "models.json"


# --- does opencode-go concern this call ---------------------------------------------

def _is_opencode_go(provider_id: str | None) -> bool:
    if not provider_id:
        return False
    provider = providers.get_provider(provider_id)
    if provider is None:
        return False
    return request_params.is_opencode_go(provider.kind_id, provider.default_base_url)


def routed_through_opencode_go(model_id: str, provider_id: str | None) -> bool:
    """Whether a call on ``model_id`` at ``provider_id`` went through
    opencode-go: its provider is an opencode-go login (whatever its name), or a
    route segment of the id names opencode-go (`opencode-go/`, `go/`, a login
    to it) for a proxy that forwards there."""
    if _is_opencode_go(provider_id):
        return True
    for segment in model_id.split("/")[:-1]:
        if segment.lower() in ROUTE_SEGMENTS or _is_opencode_go(segment):
            return True
    return False


def in_use() -> bool:
    """Whether opencode-go concerns this js: one of its logins is one."""
    from . import logins

    return any(map(_is_opencode_go, logins.load_logins()))


# --- the cache ------------------------------------------------------------------------

def _cached() -> dict:
    """The list as `write_cache` left it, or {}: never a download."""
    global _read
    path = cache_path()
    stamp = (str(path), paths.file_stamp(path))
    read = _read
    if read[0] != stamp:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        _read = read = (stamp, data if isinstance(data, dict) and data.get("version") == _CACHE_VERSION else {})
    return read[1]


def is_stale(age_max: float) -> bool:
    return time.time() - _cached().get("fetched_at", 0.0) >= age_max


def refresh() -> int:
    """Download the list into the cache now; the number of models. Raises
    when the endpoint does not answer with one."""
    response = _http_get(models_url(), timeout=FETCH_TIMEOUT_S, follow_redirects=True,
                         headers={"User-Agent": "js"})
    response.raise_for_status()
    payload = response.json()
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{models_url()} answered no model list")
    models = [{"id": entry.get("id"), "canonical_id": entry.get("canonical_id"), "cost": entry.get("cost")}
              for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    write_cache(models)
    return len(models)


def write_cache(models: list[dict], *, fetched_at: float | None = None) -> None:
    """Replace the cache with ``models`` (`id`, `canonical_id`, `cost`)."""
    payload = {"version": _CACHE_VERSION, "url": models_url(),
               "fetched_at": time.time() if fetched_at is None else fetched_at, "models": models}
    atomic.write(cache_path(), json.dumps(payload).encode("utf-8"), mode=0o600)


def ensure_fresh() -> None:
    """Start a background refresh when there is no list, or when it is older
    than MODEL_CATALOG_AGE_MAX and auto-refresh is on; never waits on the
    network."""
    from . import model_metadata

    age_max = float(model_metadata._policy("MODEL_CATALOG_AGE_MAX"))
    if not _cached() or (model_metadata._policy("MODEL_CATALOG_AUTO_REFRESH") and is_stale(age_max)):
        refresh_in_background(age_max)


def refresh_in_background(age_max: float) -> None:
    """Start `python -m js.opencode_go_prices AGE_MAX` detached, unless one
    started in the last REFRESH_CLAIM_S."""
    claim = cache_dir() / "refresh.claim"
    try:
        if claim.exists() and time.time() - claim.stat().st_mtime < REFRESH_CLAIM_S:
            return
        claim.parent.mkdir(parents=True, exist_ok=True)
        claim.touch()
        _start_refresher(age_max)
    except OSError:
        pass


def _start_refresher(age_max: float) -> None:
    subprocess.Popen(
        [sys.executable, "-P", "-m", "js.opencode_go_prices", str(age_max)],
        env={**os.environ, "JS_HOME": str(paths.home())}, cwd=str(paths.home()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


# --- the model's rules ------------------------------------------------------------------

def _row_for(model_id: str) -> dict | None:
    """opencode-go's row of the model ``model_id`` names: by its `id`, the
    name as asked first and then its other spellings, else by its
    `canonical_id` (`deepseek/deepseek-v4.1-flash-1214`)."""
    key = model_matching.name_key(model_id)
    names = (*model_matching.same_model(model_id), model_matching.without_effort(key))
    for field in ("id", "canonical_id"):
        # The first row of a name wins.
        rows = {model_matching.name_key(row[field]): row for row in reversed(_cached().get("models", ()))
                if row.get(field)}
        for name in names:
            if name in rows:
                return rows[name]
    return None


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _holds(when: dict, at: datetime) -> bool:
    """Whether condition ``when`` holds at UTC time ``at``. Every branch is
    evaluated, so a key, an operator or a value outside the grammar raises
    wherever it is."""
    results: list[bool] = []
    for key, value in when.items():
        if key == "utc_days" and set(value) == {"in"}:
            results.append(at.weekday() in [_DAYS[name.lower()] for name in value["in"]])
        elif key == "utc_hours" and value:
            now = at.hour * 60 + at.minute + at.second / 60
            results.append(all([_COMPARE[op](now, _minutes(limit)) for op, limit in value.items()]))
        elif key in ("all", "any"):
            results.append((all if key == "all" else any)([_holds(part, at) for part in value]))
        else:
            raise KeyError(key)
    return all(results)


def rule_factor(rule: dict, at: datetime) -> float:
    """The factor ``rule`` puts on a call at ``at``: 1 when it does not apply."""
    factor = rule.get("factor")
    if isinstance(factor, bool) or not isinstance(factor, (int, float)) or factor <= 0:
        return 1.0
    try:
        return float(factor) if _holds(rule.get("when", {}), at) else 1.0
    except (KeyError, TypeError, ValueError, AttributeError):
        return 1.0


def factor_at(rules: Iterable[dict], ts: float) -> float:
    """The product of the factors of the ``rules`` that apply at epoch ``ts``."""
    at = datetime.fromtimestamp(ts, UTC)
    product = 1.0
    for rule in rules:
        product *= rule_factor(rule, at)
    return product


def call_factor(model_id: str, provider_id: str | None, ts: float) -> float:
    """What opencode-go multiplies the price of a call at epoch ``ts`` by: 1
    unless the call went through it and its row of the model has a rule in
    force then. Keeps the cache fresh when opencode-go concerns this js."""
    routed = routed_through_opencode_go(model_id, provider_id)
    if routed or in_use():
        ensure_fresh()
    row = _row_for(model_id) if routed else None
    cost = row.get("cost") if row is not None else None
    return factor_at(cost.get("multipliers") or (), ts) if isinstance(cost, dict) else 1.0


def main(argv: list[str]) -> int:
    paths.configure_home()
    try:
        if is_stale(float(argv[0])):
            refresh()
    except Exception:  # noqa: BLE001 - nobody is listening; the next stale check starts another
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
