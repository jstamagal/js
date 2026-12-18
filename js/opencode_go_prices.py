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
`js --refresh-model-catalog` (`/refresh-model-catalog`) fetches it now.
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

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

import httpx

from . import model_matching, oslock, paths, providers, request_params

_CACHE_VERSION = 1
FETCH_TIMEOUT_S = 30.0
# Seconds a freshness answer is reused, and a background refresh has to itself.
CHECK_S = 60.0
REFRESH_CLAIM_S = 300.0
# The route segments that name opencode-go in a proxy's model id
# (`cpa/opencode-go/deepseek-v4.1-flash`, `cpa/go/deepseek-v4.1-flash`).
ROUTE_SEGMENTS = frozenset({*request_params.OPENCODE_GO_PROVIDERS, "go"})
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_NAMES = {**{day: day for day in _DAYS},
              **{name: name[:3] for name in ("monday", "tuesday", "wednesday", "thursday", "friday",
                                             "saturday", "sunday")}}
# The download; offline tests replace it.
_http_get = httpx.get

_lock = RLock()
_checked: list = []   # [(key, monotonic time)] of the last freshness check
_loaded: list = []    # [(file stamp, rows)] of the last read of the cache


def models_url() -> str:
    provider = providers.get_provider("opencode-go")
    base = provider.default_base_url if provider is not None else None
    return f"{(base or 'https://opencode.ai/zen/go/v1').rstrip('/')}/models"


def cache_dir() -> Path:
    return paths.cache_root() / "opencode-go"


def cache_path() -> Path:
    return cache_dir() / "models.json"


def _claim_path() -> Path:
    return cache_dir() / "refresh.claim"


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


def _has_login() -> bool:
    try:
        from . import logins
        return any(_is_opencode_go(name) for name in logins.load_logins())
    except Exception:  # noqa: BLE001 - a broken login store means no login
        return False


# --- the cache ------------------------------------------------------------------------

def _rows() -> tuple[dict, ...]:
    """The cached models, or none: never a download."""
    path = cache_path()
    stamp = (str(path), paths.file_stamp(path))
    with _lock:
        if _loaded and _loaded[0][0] == stamp:
            return _loaded[0][1]
        rows: tuple[dict, ...] = ()
        if stamp[1] is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict) and data.get("version") == _CACHE_VERSION and isinstance(data.get("models"), list):
                rows = tuple(row for row in data["models"] if isinstance(row, dict))
        _loaded[:] = [(stamp, rows)]
        return rows


def _fetched_at() -> float | None:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
        return float(data["fetched_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def is_stale(age_max: float, *, now: float | None = None) -> bool:
    fetched = _fetched_at()
    return fetched is None or (time.time() if now is None else now) - fetched >= age_max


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
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": _CACHE_VERSION, "url": models_url(),
               "fetched_at": time.time() if fetched_at is None else fetched_at, "models": models}
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False,
                                     prefix=".models.", suffix=".json") as stream:
        json.dump(payload, stream)
    os.replace(stream.name, path)


def ensure_fresh() -> None:
    """Start a background refresh when there is no list, or when it is older
    than MODEL_CATALOG_AGE_MAX and auto-refresh is on; never waits on the
    network. The answer is reused for CHECK_S."""
    from . import model_metadata

    auto, age_max = model_metadata._policy("MODEL_CATALOG_AUTO_REFRESH"), model_metadata._policy("MODEL_CATALOG_AGE_MAX")
    key = (str(cache_path()), paths.file_stamp(cache_path()), auto, age_max)
    with _lock:
        if _checked and _checked[0][0] == key and time.monotonic() - _checked[0][1] < CHECK_S:
            return
        _checked[:] = [(key, time.monotonic())]
    if _fetched_at() is None or (auto and is_stale(float(age_max))):
        refresh_in_background(float(age_max))


def in_use() -> bool:
    """Whether opencode-go concerns this js: one of its logins is one."""
    return _has_login()


def refresh_in_background(age_max: float) -> bool:
    """Start `python -m js.opencode_go_prices AGE_MAX` detached, unless one
    started in the last REFRESH_CLAIM_S. True when it started one."""
    claim = _claim_path()
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
        with oslock.held(claim.parent, oslock.EXCLUSIVE, wait=False):
            try:
                if time.time() - claim.stat().st_mtime < REFRESH_CLAIM_S:
                    return False
            except FileNotFoundError:
                pass
            claim.touch()
            _start_refresher(age_max)
    except OSError:
        return False
    return True


def _start_refresher(age_max: float) -> None:
    subprocess.Popen(
        [sys.executable, "-m", "js.opencode_go_prices", str(age_max)],
        env={**os.environ, "JS_HOME": str(paths.home())}, cwd=str(paths.home()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def refresh_if_older(age_max: float) -> bool:
    """Refresh unless the cache is younger than ``age_max`` or another process
    is refreshing it now. True when it refreshed."""
    claim = _claim_path()
    claim.parent.mkdir(parents=True, exist_ok=True)
    with open(claim, "a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        if not is_stale(age_max):
            return False
        refresh()
        return True


# --- the model's rules ------------------------------------------------------------------

def _row_for(model_id: str, rows: Iterable[dict]) -> dict | None:
    """opencode-go's row of the model ``model_id`` names: by its `id`, the
    name as asked first and then its other spellings, else by its
    `canonical_id` (`deepseek/deepseek-v4.1-flash-1214`)."""
    rows = list(rows)
    key = model_matching.name_key(model_id)
    names = [*dict.fromkeys((*model_matching.same_model(model_id), model_matching.without_effort(key)))]

    def keyed(field: str) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for row in rows:
            value = row.get(field)
            if isinstance(value, str) and value:
                found.setdefault(model_matching.name_key(value), row)
        return found

    for index in (keyed("id"), keyed("canonical_id")):
        for name in names:
            if name in index:
                return index[name]
    return None


def multipliers(model_id: str, provider_id: str | None = None) -> list[dict]:
    """The multiplier rules opencode-go applies to ``model_id``, from the
    cache; none for a call that did not go through opencode-go."""
    if not routed_through_opencode_go(model_id, provider_id):
        return []
    row = _row_for(model_id, _rows())
    cost = row.get("cost") if row is not None else None
    rules = cost.get("multipliers") if isinstance(cost, dict) else None
    return [rule for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else []


class _Unknown(Exception):
    """A rule names something outside the grammar; it does not apply."""


def _minutes(value: Any) -> float:
    if not isinstance(value, str):
        raise _Unknown
    hours, sep, minutes = value.partition(":")
    if not sep or not hours.isdigit() or not minutes.isdigit():
        raise _Unknown
    return int(hours) * 60 + int(minutes)


_COMPARE = {"gte": float.__ge__, "gt": float.__gt__, "lt": float.__lt__, "lte": float.__le__}


def _holds(when: Any, at: datetime) -> bool:
    """Whether condition ``when`` holds at UTC time ``at``. Every branch is
    evaluated, so an unknown key anywhere raises `_Unknown`."""
    if not isinstance(when, dict):
        raise _Unknown
    results: list[bool] = []
    for key, value in when.items():
        if key == "utc_days":
            if not isinstance(value, dict) or set(value) != {"in"} or not isinstance(value["in"], list):
                raise _Unknown
            names = [str(day).lower() for day in value["in"]]
            if not all(name in _DAY_NAMES for name in names):
                raise _Unknown
            days = {_DAY_NAMES[name] for name in names}
            results.append(_DAYS[at.weekday()] in days)
        elif key == "utc_hours":
            if not isinstance(value, dict) or not value or not set(value) <= set(_COMPARE):
                raise _Unknown
            now = float(at.hour * 60 + at.minute + at.second / 60)
            results.append(all(_COMPARE[op](now, float(_minutes(limit))) for op, limit in value.items()))
        elif key in ("all", "any"):
            if not isinstance(value, list):
                raise _Unknown
            parts = [_holds(part, at) for part in value]
            results.append(all(parts) if key == "all" else any(parts))
        else:
            raise _Unknown
    return all(results)


def rule_factor(rule: dict, at: datetime) -> float:
    """The factor ``rule`` puts on a call at ``at``: 1 when it does not apply."""
    factor = rule.get("factor")
    if isinstance(factor, bool) or not isinstance(factor, (int, float)) or factor <= 0:
        return 1.0
    try:
        return float(factor) if _holds(rule.get("when", {}), at) else 1.0
    except _Unknown:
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
    if routed or _has_login():
        try:
            ensure_fresh()
        except Exception:  # noqa: BLE001 - a refresh failure leaves the cache as it is
            pass
    if not routed:
        return 1.0
    return factor_at(multipliers(model_id, provider_id), ts)


def main(argv: list[str]) -> int:
    paths.configure_home()
    try:
        refresh_if_older(float(argv[0]))
    except Exception:  # noqa: BLE001 - nobody is listening; the next stale check starts another
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
