"""A call that went through opencode-go costs what opencode-go deducts at the
call's own UTC time: its models endpoint's `multipliers` (DeepSeek's weekday
peak hours x2) scale the base price."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from modelsdotdev import Cost

from js import listings, logins, model_catalog, model_metadata, opencode_go_prices as go, usage

PEAK_RULE = {
    "when": {
        "utc_days": {"in": ["mon", "tue", "wed", "thu", "fri"]},
        "any": [
            {"all": [{"utc_hours": {"gte": "01:00"}}, {"utc_hours": {"lt": "04:00"}}]},
            {"all": [{"utc_hours": {"gte": "06:00"}}, {"utc_hours": {"lt": "10:00"}}]},
        ],
    },
    "factor": 2,
}
FLASH = {"text": {"input": {"price": 0.15, "cache": {"read": 0.003}}, "output": {"price": 0.6}},
         "multipliers": [PEAK_RULE]}
# What opencode-go's endpoint answered on 2026-12-17, cut to the shapes that matter.
MODELS = [
    {"id": "deepseek-v4.1-flash", "canonical_id": "deepseek/deepseek-v4.1-flash-1214", "cost": FLASH},
    {"id": "glm-5.3", "canonical_id": "zhipuai/glm-5.3",
     "cost": {"text": {"input": {"price": 1.4, "cache": {"read": 0.26}}, "output": {"price": 4.4}}}},
    {"id": "go-only-name", "canonical_id": "somelab/known-elsewhere-0101", "cost": FLASH},
]
BASE = (Cost(input=0.15, output=0.6, min_context=0, cache_read=0.003),)


def _at(day: int, hour: int, minute: int = 0, second: int = 0) -> float:
    """Epoch of 2026-12-<day> at that UTC time; the 14th is a Monday."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC).timestamp()


TUE_PEAK, TUE_OFF, SAT_PEAK_HOUR = _at(15, 2, 30), _at(15, 5), _at(19, 2, 30)


@pytest.fixture
def cached(monkeypatch):
    """opencode-go's list in this test's cache, fetched just now; every
    model priced at the base price."""
    go.write_cache(MODELS)
    monkeypatch.setattr(model_metadata, "model_prices", lambda model, provider=None: BASE)
    started = []
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda _module, age_max: started.append(age_max))
    return started


def _cost(model, provider, ts, tokens=1_000_000):
    return usage.call_usage(SimpleNamespace(input_tokens=tokens), model=model, provider_id=provider, at=ts).cost


@pytest.mark.parametrize("model,provider", [
    ("deepseek-v4.1-flash", "opencode-go"),
    ("opencode-go/deepseek-v4.1-flash", "cpa"),
    ("go/deepseek-v4.1-flash", "cpa"),
    ("cpa/opencode-go/deepseek-v4.1-flash", None),
    # A spelling of the model, and its canonical id, find the same row.
    ("opencode-go/deepseek-v4.1-1214", "cpa"),
    ("opencode-go/deepseek-v4.1-flash-1214", "cpa"),
])
def test_a_weekday_peak_call_through_opencode_go_costs_double(cached, model, provider):
    assert _cost(model, provider, TUE_OFF) == pytest.approx(0.15)
    assert _cost(model, provider, SAT_PEAK_HOUR) == pytest.approx(0.15)
    assert _cost(model, provider, TUE_PEAK) == pytest.approx(0.30)


def test_a_second_opencode_go_login_is_opencode_go(cached):
    logins.save_login(logins.Login(provider_id="go01", provider_base_url="https://opencode.ai/zen/go/v1",
                                   provider_api_key="sk"))
    assert _cost("deepseek-v4.1-flash", "go01", TUE_PEAK) == pytest.approx(0.30)


def test_the_row_is_found_by_canonical_id(cached):
    assert _cost("opencode-go/known-elsewhere-0101", "cpa", TUE_PEAK) == pytest.approx(0.30)


@pytest.mark.parametrize("model,provider", [
    ("deepseek-v4.1-flash", "deepseek"),
    ("deepseek-flash", "deepseek"),
    ("exp/free/deepseek-flash-latest", "cpa"),
    ("deepseek/deepseek-v4.1-flash-1214", "openrouter"),
])
def test_a_call_that_did_not_go_through_opencode_go_has_no_multiplier(cached, model, provider):
    assert _cost(model, provider, TUE_PEAK) == pytest.approx(0.15)


def test_a_model_with_no_multipliers_costs_the_same_at_peak(cached):
    assert _cost("glm-5.3", "opencode-go", TUE_PEAK) == _cost("glm-5.3", "opencode-go", TUE_OFF) == pytest.approx(0.15)


def test_the_factor_scales_the_whole_call(cached):
    call = usage.call_usage(SimpleNamespace(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=500_000),
                            model="deepseek-v4.1-flash", provider_id="opencode-go", at=TUE_PEAK)
    assert call.cost == pytest.approx(2 * (500_000 * 0.15 + 500_000 * 0.003 + 1_000_000 * 0.6) / 1e6)


@pytest.mark.parametrize("ts,factor", [
    (_at(15, 1, 0), 2), (_at(15, 3, 59, 59), 2), (_at(15, 4, 0), 1), (_at(15, 0, 59), 1),
    (_at(15, 5, 59), 1), (_at(15, 6, 0), 2), (_at(18, 9, 59), 2), (_at(18, 10, 0), 1),
    (_at(14, 2), 2), (_at(20, 7), 1), (_at(19, 7), 1),
])
def test_nested_any_and_all_are_evaluated_right(ts, factor):
    assert go.factor_at([PEAK_RULE], ts) == factor


def test_deeper_nesting_and_the_other_comparisons():
    rule = {"when": {"all": [{"any": [{"utc_days": {"in": ["sat"]}},
                                      {"all": [{"utc_hours": {"gt": "12:00", "lte": "13:00"}}]}]}]},
            "factor": 3}
    assert go.factor_at([rule], _at(19, 23)) == 3        # Saturday
    assert go.factor_at([rule], _at(15, 13, 0)) == 3     # lte 13:00
    assert go.factor_at([rule], _at(15, 12, 0)) == 1     # not gt 12:00
    assert go.factor_at([rule], _at(15, 13, 1)) == 1
    assert go.factor_at([{"when": {"utc_days": {"in": ["Tuesday"]}}, "factor": 2}], TUE_OFF) == 2


def test_rules_that_apply_multiply():
    always = {"when": {"utc_hours": {"gte": "00:00"}}, "factor": 1.5}
    assert go.factor_at([PEAK_RULE, always], TUE_PEAK) == 3
    assert go.factor_at([PEAK_RULE, always], TUE_OFF) == 1.5


@pytest.mark.parametrize("when", [
    {"utc_days": {"in": ["tue"]}, "region": {"in": ["eu"]}},
    {"utc_days": {"not_in": ["sun"]}},
    {"utc_hours": {"after": "01:00"}},
    {"utc_hours": {"gte": "1am"}},
    {"utc_days": {"in": ["tuesday-ish", "tue"]}},
    # An unknown key in the branch that does not match still spoils the rule.
    {"any": [{"utc_hours": {"gte": "00:00"}}, {"moon": "full"}]},
    {"all": "everything"},
])
def test_an_unknown_key_means_the_rule_does_not_apply(when, capsys, caplog):
    assert go.factor_at([{"when": when, "factor": 2}], TUE_PEAK) == 1
    assert go.factor_at([{"when": when, "factor": 2}, PEAK_RULE], TUE_PEAK) == 2
    assert capsys.readouterr() == ("", "")
    assert caplog.records == []


@pytest.mark.parametrize("factor", [None, "2", 0, -1, True])
def test_a_rule_without_a_positive_factor_does_not_apply(factor):
    assert go.factor_at([{**PEAK_RULE, "factor": factor}], TUE_PEAK) == 1


def test_the_usage_record_time_is_the_time_the_call_is_priced_at(cached, monkeypatch, tmp_path):
    session = tmp_path / "s.jsonl"
    monkeypatch.setattr(usage.time, "time", lambda: TUE_PEAK)
    call = usage.record(SimpleNamespace(input_tokens=1_000_000), model="opencode-go/deepseek-v4.1-flash",
                        provider_id="cpa", session_file=session)
    assert call.cost == pytest.approx(0.30)
    records = [json.loads(line) for line in session.read_text().splitlines() if '"kind":"usage"' in line]
    assert records[-1]["ts"] == TUE_PEAK and records[-1]["call"]["cost"] == pytest.approx(0.30)


def test_the_model_list_price_filter_uses_the_off_peak_price(cached, monkeypatch):
    monkeypatch.setattr(usage.time, "time", lambda: TUE_PEAK)
    assert listings.blended_price("opencode-go", "deepseek-v4.1-flash") == pytest.approx((3 * 0.15 + 0.6) / 4)


def test_a_stale_cache_is_used_offline_while_a_refresh_runs_in_the_background(cached):
    go.write_cache(MODELS, fetched_at=0.0)
    assert _cost("opencode-go/deepseek-v4.1-flash", "cpa", TUE_PEAK) == pytest.approx(0.30)
    assert len(cached) == 1  # started, not waited on


def test_a_fresh_cache_starts_no_refresh(cached):
    assert _cost("opencode-go/deepseek-v4.1-flash", "cpa", TUE_PEAK) == pytest.approx(0.30)
    assert cached == []


def test_no_list_and_no_network_leaves_the_base_price(cached):
    go.cache_path().unlink()
    assert _cost("opencode-go/deepseek-v4.1-flash", "cpa", TUE_PEAK) == pytest.approx(0.15)
    assert len(cached) == 1


def test_nothing_is_fetched_when_opencode_go_is_not_in_use(cached):
    go.cache_path().unlink()
    _cost("deepseek-flash", "deepseek", TUE_PEAK)
    assert cached == []


def test_an_opencode_go_login_keeps_the_list_fresh(cached):
    go.cache_path().unlink()
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    _cost("deepseek-flash", "deepseek", TUE_PEAK)
    assert len(cached) == 1


@pytest.fixture
def auto_refresh_off(monkeypatch):
    from contextvars import ContextVar

    monkeypatch.setattr(model_metadata, "_policy_settings", ContextVar("test_go_policy", default=None))
    model_metadata.bind_settings({"MODEL_CATALOG_AUTO_REFRESH": False})


def test_with_auto_refresh_off_a_missing_list_is_still_fetched_once(cached, auto_refresh_off):
    go.cache_path().unlink()
    _cost("opencode-go/deepseek-v4.1-flash", "cpa", TUE_PEAK)
    assert len(cached) == 1


def test_with_auto_refresh_off_a_stale_list_is_kept(cached, auto_refresh_off):
    go.write_cache(MODELS, fetched_at=0.0)
    assert _cost("opencode-go/deepseek-v4.1-flash", "cpa", TUE_PEAK) == pytest.approx(0.30)
    assert cached == []


def test_a_forced_catalog_refresh_fetches_the_list_when_opencode_go_is_in_use(cached, monkeypatch):
    logins.save_login(logins.Login(provider_id="opencode-go", provider_api_key="sk"))
    monkeypatch.setattr(model_metadata, "refresh_catalog", lambda: SimpleNamespace(
        checked_at=None, model_count=1, provider_count=1, db_path="db"))
    fetched = []
    monkeypatch.setattr(go, "refresh", lambda: fetched.append(True) or 3)
    said = []
    monkeypatch.setattr(model_metadata.msgs, "say", lambda message, **fields: said.append((message, fields)))
    assert model_metadata.force_refresh_model_catalog()
    assert fetched == [True]
    assert (model_metadata.msgs.OPENCODE_GO_PRICES_REFRESHED, {"models": 3, "path": go.cache_path()}) in said


def test_refresh_keeps_id_canonical_id_and_cost(monkeypatch):
    payload = {"object": "list", "data": [{**MODELS[0], "name": "DeepSeek V4.1 Flash 1214", "go": {}}]}
    seen = []

    def get(url, **kwargs):
        seen.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(go, "_http_get", get)
    assert go.refresh() == 1
    assert seen == ["https://opencode.ai/zen/go/v1/models"]
    assert json.loads(go.cache_path().read_text())["models"] == [MODELS[0]]
    assert not go.is_stale(3600)


def test_the_offline_suite_downloads_nothing():
    with pytest.raises(RuntimeError, match="not downloading"):
        go.refresh()
