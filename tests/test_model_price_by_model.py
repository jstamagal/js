"""A call is priced by the model it ran, not the route it took: the maker's
models.dev row first, any seller's row when the maker has none, and $0 on the
user's own hardware."""

from types import SimpleNamespace

import pytest
from modelsdotdev import Cost

from js import model_catalog, model_metadata, usage

ANTHROPIC_OPUS = Cost(input=5.0, output=25.0, min_context=0)
ANTHROPIC_OPUS_LONG = Cost(input=10.0, output=50.0, min_context=200_000)
DEEPSEEK_FLASH = Cost(input=0.15, output=0.6, min_context=0)
OPENCODE_FLASH = Cost(input=0.12, output=0.48, min_context=0)
OPENCODE_GO_FLASH = Cost(input=0.2, output=0.8, min_context=0)
OPENCODE_GO_FAST = Cost(input=0.3, output=1.2, min_context=0)

# Every row of a small catalog, and its price (None: listed, not priced).
CATALOG = {
    "anthropic:claude-opus-5": [ANTHROPIC_OPUS_LONG, ANTHROPIC_OPUS],
    "openrouter:anthropic/claude-opus-5": [Cost(input=6.0, output=30.0, min_context=0)],
    "cpa-like-reseller:claude-opus-5": [Cost(input=1.0, output=1.0, min_context=0)],
    # models.dev's deepseek row of DeepSeek V4.1 Flash is `deepseek-flash`.
    "deepseek:deepseek-flash": [DEEPSEEK_FLASH],
    "aaa-reseller:deepseek-v4.1-flash": [Cost(input=9.0, output=9.0, min_context=0)],
    "opencode:deepseek-v4.1-flash": [OPENCODE_FLASH],
    "opencode-go:deepseek-v4.1-flash": [OPENCODE_GO_FLASH],
    # Nobody's maker row: opencode-go's own price is what the owner pays there.
    "opencode:deepseek-v4.1-flash-fast": [Cost(input=0.6, output=2.4, min_context=0)],
    "opencode-go:deepseek-v4.1-flash-fast": [OPENCODE_GO_FAST],
    "baseten:deepseek-v4.1-flash-fast": [Cost(input=0.1, output=0.1, min_context=0)],
    "openrouter:deepseek/deepseek-v4.1-flash-1214": [Cost(input=0.03, output=0.4, min_context=0)],
    "zai:glm-5.3": [Cost(input=1.4, output=4.4, min_context=0)],
    "zhipuai:glm-5.3": [Cost(input=1.2, output=4.2, min_context=0)],
    "mistral:zai-glm-5-3": [Cost(input=2.0, output=6.0, min_context=0)],
    "xai:grok-imagine-video": None,
}


def _install(monkeypatch, catalog):
    rows = tuple(model_catalog.ModelRow(*name.split(":", 1), 200_000, 8_000, None) for name in catalog)
    model_metadata.reset_caches()
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)

    def get_model_by_id(name):
        if name not in catalog:
            return None
        return SimpleNamespace(cost=catalog[name])

    monkeypatch.setattr(model_metadata.modelsdotdev, "get_model_by_id", get_model_by_id)


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    monkeypatch.setattr(model_metadata, "ensure_fresh_catalog", lambda: None)
    _install(monkeypatch, CATALOG)
    yield
    model_metadata.reset_caches()


def _first(model, provider):
    tiers = model_metadata.model_prices(model, provider)
    return None if tiers is None else tiers[0]


@pytest.mark.parametrize("model,provider", [
    ("claude-opus-5", "cpa"),
    ("opencode-go/claude-opus-5", "cpa"),
    ("cpa/claude-opus-5", None),
    ("claude-opus-5", "openrouter"),
    ("anthropic/claude-opus-5", "openrouter"),
])
def test_a_routed_claude_costs_what_anthropic_charges(model, provider):
    assert model_metadata.model_prices(model, provider) == (ANTHROPIC_OPUS, ANTHROPIC_OPUS_LONG)


def test_the_makers_price_tiers_come_along():
    call = usage.call_usage(SimpleNamespace(input_tokens=300_000), model="claude-opus-5", provider_id="cpa")
    assert call.cost == pytest.approx(300_000 * 10.0 / 1_000_000)


DEEPSEEK_FLASH_SPELLINGS = [
    ("exp/free/deepseek-flash-latest", "cpa"),
    ("go/deepseek-v4.1-flash", "cpa"),
    ("deepseek-v4.1-flash", "opencode-go"),
    ("deepseek-flash", "cpa"),
    ("deepseek-v4.1-1214", "cpa"),
    ("deepeek-v4.1-1214", "cpa"),
    ("exp/uncensored/deepeek-v4.1-1214", "cpa"),
    ("exp/fast/uncensored/deepseek-v4.1", "cpa"),
    ("uncensored/deepseek-v4.1", "cpa"),
    ("deepseek-v4.1-flash-1214", "openrouter"),
    ("cpa/free/uncensored/deepseek-v4.1-1214", None),
]


@pytest.mark.parametrize("model,provider", DEEPSEEK_FLASH_SPELLINGS)
def test_every_spelling_of_deepseek_v4_1_flash_costs_what_deepseek_charges(model, provider):
    assert _first(model, provider) == DEEPSEEK_FLASH


@pytest.mark.parametrize("model,provider", [
    (model, provider) for model, provider in DEEPSEEK_FLASH_SPELLINGS if provider in ("cpa", None)])
def test_a_model_its_maker_does_not_price_takes_opencodes_price(monkeypatch, model, provider):
    _install(monkeypatch, {**CATALOG, "deepseek:deepseek-flash": None})
    assert _first(model, provider) == OPENCODE_FLASH


@pytest.mark.parametrize("model,provider", [
    ("deepseek-v4.1-flash", "opencode-go"),
    ("opencode-go/deepseek-v4.1-flash", None),
    ("opencode-go/deepseek-v4.1-flash", "cpa"),  # cpa passing it on to opencode-go
])
def test_a_model_its_maker_does_not_price_takes_the_routes_own_price_first(monkeypatch, model, provider):
    _install(monkeypatch, {**CATALOG, "deepseek:deepseek-flash": None})
    assert _first(model, provider) == OPENCODE_GO_FLASH


def test_the_makers_price_still_beats_the_routes():
    assert _first("deepseek-v4.1-flash", "opencode-go") == DEEPSEEK_FLASH


@pytest.mark.parametrize("model,provider,price", [
    ("deepseek-v4.1-flash-fast", "opencode-go", OPENCODE_GO_FAST),
    ("opencode-go/deepseek-v4.1-flash-fast", "cpa", OPENCODE_GO_FAST),
    ("deepseek-v4.1-flash-fast", "cpa", Cost(input=0.6, output=2.4, min_context=0)),  # opencode's
])
def test_opencode_go_flash_fast_costs_what_opencode_go_charges(model, provider, price):
    assert _first(model, provider) == price


def test_glm_costs_what_zai_charges_even_under_a_resellers_maker_word():
    assert _first("zai-glm-5-3", "mistral").input == 1.4
    # A login of the shape cliproxyapi is a proxy to other people's hardware.
    for proxy in ("cpa", "cliproxyapi"):
        assert _first("uncensored/glm-5.3", proxy).input == 1.4


@pytest.mark.parametrize("model,provider", [
    ("claude-opus-5", "local"),
    ("deepseek-flash", "local"),
    ("qwen4-35b-a3b", "local"),
    ("claude-opus-5", "ollama"),
    ("gpt-5", "llama.cpp"),
])
def test_own_hardware_costs_nothing_whatever_model_it_runs(model, provider):
    tier = _first(model, provider)
    assert (tier.input, tier.output, tier.cache_read, tier.cache_write) == (0, 0, 0, 0)
    call = usage.call_usage(SimpleNamespace(input_tokens=1_000, output_tokens=100), model=model, provider_id=provider)
    assert call.cost == 0


@pytest.mark.parametrize("model,provider", [
    ("spark-1.3", "cpa"),
    ("exp/free/no-such-model", "cpa"),
    ("grok-imagine-video", "cpa"),  # listed, but nobody prices it
])
def test_a_model_no_row_prices_stays_unpriced(model, provider):
    assert model_metadata.model_prices(model, provider) is None
    call = usage.call_usage(SimpleNamespace(input_tokens=1_000), model=model, provider_id=provider)
    assert call.cost is None


def test_a_name_ending_like_an_effort_is_not_priced_as_the_smaller_model(monkeypatch):
    """js-35yf: with only `qwen3-max-preview` listed, `qwen3-max` has no known
    price; `qwen3`'s would be a false one."""
    rows = tuple(model_catalog.ModelRow("alibaba", model, 32768, 8192, None, "qwen", "2025-09-01")
                 for model in ("qwen3", "qwen3-max-preview"))
    monkeypatch.setattr(model_metadata, "_rows", lambda word: rows)

    assert model_metadata.price_rows("qwen3-max") == []
    assert model_metadata.price_rows("qwen3-high") == ["alibaba:qwen3"]
