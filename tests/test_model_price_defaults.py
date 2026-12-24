"""Typed default price tiers follow the same zero-threshold rule as billing."""

from types import SimpleNamespace

import pytest
from modelsdotdev import Cost

from js import model_metadata, usage


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    model_metadata.reset_caches()
    monkeypatch.setattr(model_metadata, "ensure_fresh_catalog", lambda: None)
    yield
    model_metadata.reset_caches()


def prices(monkeypatch, tiers):
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _name: SimpleNamespace(cost=tiers))
    return model_metadata.model_prices("test-model", "openai")


@pytest.mark.parametrize("default_minimum", [None, 0])
def test_default_price_tier_sorts_before_context_premium(monkeypatch, default_minimum):
    default = Cost(input=1.0, output=2.0, min_context=default_minimum)
    premium = Cost(input=10.0, output=20.0, min_context=200_000)
    tiers = prices(monkeypatch, [premium, default])
    assert tiers == (default, premium)
    assert tiers[0] is default and tiers[1] is premium


@pytest.mark.parametrize("prompt,cost", [(100_000, 0.1), (200_000, 0.2), (200_001, 2.00001), (1_000_000, 10.0)])
def test_actual_usage_is_priced_with_default_and_premium_tiers(monkeypatch, prompt, cost):
    default = Cost(input=1.0, output=2.0, min_context=None)
    premium = Cost(input=10.0, output=20.0, min_context=200_000)
    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", lambda _name: SimpleNamespace(cost=[premium, default]))
    call = usage.call_usage(SimpleNamespace(input_tokens=prompt), model="test-model", provider_id="openai")
    assert call.cost == pytest.approx(cost)


def test_equal_default_thresholds_keep_both_tiers(monkeypatch):
    absent = Cost(input=1.0, output=2.0, min_context=None)
    zero = Cost(input=3.0, output=4.0, min_context=0)
    assert sorted(prices(monkeypatch, [absent, zero]), key=lambda tier: tier.input) == [absent, zero]


def test_absent_prices_still_have_no_invented_cost(monkeypatch):
    assert prices(monkeypatch, []) is None
    call = usage.call_usage(SimpleNamespace(input_tokens=100), model="test-model", provider_id="openai")
    assert call.cost is None
