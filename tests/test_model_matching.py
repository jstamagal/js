"""model_matching: which catalog row answers a routed model name."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from js import model_matching as M


def row(provider, model, family, date, window):
    return SimpleNamespace(provider_id=provider, model_id=model, family=family,
                           release_date=date, context_window=window)


CASES = [
    # A maker's real `-latest` id keeps its own limits over a newer maker sibling
    # and a reseller relist.
    ("gpt-5.2-chat-latest", [
        row("openai", "gpt-5.2-chat-latest", "gpt-5.2-chat", "2025-12-11", 128000),
        row("openai", "gpt-5.2-chat", "gpt-5.2-chat", "2026-02-01", 400000),
        row("abacus", "gpt-5.2-chat-latest", "gpt-5.2-chat-latest", "2026-01-01", 400000),
    ], ("openai", "gpt-5.2-chat-latest", 128000)),
    # A reseller alias row with a refresh date never wins the family (:329, :327).
    ("claude-opus-latest", [
        row("edenai", "anthropic/claude-opus-latest", "claude-opus-latest", "2026-09-22", 1000000),
        row("anthropic", "claude-opus-5", "claude-opus", "2026-07-24", 1000000),
        row("anthropic", "claude-opus-4-1", "claude-opus", "2025-08-01", 200000),
    ], ("anthropic", "claude-opus-5", 1000000)),
    ("opus-latest", [
        row("edenai", "anthropic/claude-opus-latest", "claude-opus-latest", "2026-09-22", 1000000),
        row("anthropic", "claude-opus-5", "claude-opus", "2026-07-24", 1000000),
    ], ("anthropic", "claude-opus-5", 1000000)),
    # The maker beats a reseller with a later date (:327).
    ("gpt-5-mini-latest", [
        row("jiekou", "gpt-5-mini", "gpt-5-mini", "2026-01-01", 400000),
        row("openai", "gpt-5-mini", "gpt-5-mini", "2025-11-01", 128000),
    ], ("openai", "gpt-5-mini", 128000)),
    # Resellers only, three windows: no majority -> the smallest, either date order (:332).
    ("gpt-5.1-codex-max", [
        row("abacus", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-03-01", 400000),
        row("edenai", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-02-01", 272000),
        row("ofox", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-01-01", 256000),
    ], ("ofox", "gpt-5.1-codex-max", 256000)),
    ("gpt-5.1-codex-max", [
        row("abacus", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-01-01", 400000),
        row("edenai", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-02-01", 272000),
        row("ofox", "gpt-5.1-codex-max", "gpt-5.1-codex", "2026-03-01", 256000),
    ], ("ofox", "gpt-5.1-codex-max", 256000)),
    # A literal `-max` row answers for itself (:331 boundary).
    ("kimi-k2-max", [
        row("moonshotai", "kimi-k2-max", "kimi-k2", "2026-01-01", 131072),
        row("moonshotai", "kimi-k2", "kimi-k2", "2025-12-01", 131072),
    ], ("moonshotai", "kimi-k2-max", 131072)),
    ("claude-opus-4-high", [
        row("anthropic", "claude-opus-4", "claude-opus", "2025-05-01", 200000),
        row("resellerx", "claude-opus-4", "claude-opus", "2026-01-01", 250000),
    ], ("anthropic", "claude-opus-4", 200000)),
    # Two resellers copying one number never outvote the maker.
    ("gpt-7", [
        row("openai", "gpt-7", "gpt-7", "2026-01-01", 128000),
        row("r1", "gpt-7", "gpt-7", "2026-02-01", 400000),
        row("r2", "gpt-7", "gpt-7", "2026-03-01", 400000),
    ], ("openai", "gpt-7", 128000)),
    ("gpt-8", [
        row("openai", "gpt-8", "gpt-8", "2026-01-01", 128000),
        row("r1", "gpt-8", "gpt-8", "2026-02-01", 64000),
    ], ("openai", "gpt-8", 128000)),
    # No window is no vote: a stated window beats None (a None window
    # means compaction never fires, context_budget.py:397-407).
    ("gpt-none-1", [
        row("openai", "gpt-none-1", "gpt-none-1", "2026-01-01", None),
        row("r1", "gpt-none-1", "gpt-none-1", "2026-02-01", 400000),
    ], ("r1", "gpt-none-1", 400000)),
    ("gpt-none-2", [
        row("openai", "gpt-none-2", "gpt-none-2", "2026-01-01", 128000),
        row("r1", "gpt-none-2", "gpt-none-2", "2026-02-01", None),
    ], ("openai", "gpt-none-2", 128000)),
    ("gpt-none-3", [
        row("a", "gpt-none-3", "gpt-none-3", "2026-01-01", None),
        row("b", "gpt-none-3", "gpt-none-3", "2026-02-01", None),
    ], ("b", "gpt-none-3", None)),
    # POLICY, NOT TRUTH: with no maker row the majority of resellers wins; two
    # copying one wrong number outvote the one right one.
    ("gpt-9", [
        row("a", "gpt-9", "gpt-9", "2026-01-01", 400000),
        row("b", "gpt-9", "gpt-9", "2026-02-01", 400000),
        row("c", "gpt-9", "gpt-9", "2026-03-01", 256000),
    ], ("b", "gpt-9", 400000)),
    # Duplicate maker rows that disagree: the smaller.
    ("gpt-10", [
        row("openai", "gpt-10", "gpt-10", "2026-01-01", 128000),
        row("openai", "gpt-10", "gpt-10", "2026-01-01", 400000),
        row("r1", "gpt-10", "gpt-10", "2026-02-01", 400000),
        row("r2", "gpt-10", "gpt-10", "2026-02-01", 400000),
    ], ("openai", "gpt-10", 128000)),
    # `-max` is this model's name, not an effort of the smaller one (js-35yf).
    ("alibaba/qwen3-max", [
        row("alibaba", "qwen3", "qwen", "2025-04-01", 32768),
        row("alibaba", "qwen3-max-preview", "qwen", "2025-09-01", 262144),
    ], ("alibaba", "qwen3-max-preview", 262144)),
    # What a route puts behind a name leaves the maker's row first, not the
    # longest id or the first seller's (js-llk5, js-6myq).
    *((f"deepseek-v4-pro{tail}", [
        row("aaa", "deepseek-v4-pro", "deepseek", "2026-01-01", 64000),
        row("deepseek", "deepseek-v4-pro", "deepseek", "2026-01-01", 1000000),
        row("zzz", "router/deepseek-v4-pro", "deepseek", "2026-01-01", 128000),
    ], ("deepseek", "deepseek-v4-pro", 1000000)) for tail in (":cloud", "[1m]", "@20260101", ":cloud-high")),
    # A tag the catalog's own id has stays when the effort goes.
    ("amazon.nova-pro-v1:0-high", [
        row("amazon-bedrock", "amazon.nova-pro-v1:0", "nova", "2025-01-01", 300000),
    ], ("amazon-bedrock", "amazon.nova-pro-v1:0", 300000)),
    # ollama's family:size is the model of that size.
    ("qwen3.6:35b-a3b", [
        row("nan", "qwen3.6", "qwen", "2026-04-01", 131072),
        row("alibaba", "qwen3.6-35b-a3b", "qwen", "2026-04-01", 262144),
    ], ("alibaba", "qwen3.6-35b-a3b", 262144)),
]


def test_a_router_named_like_the_first_path_segment_is_not_the_model():
    assert M.match_routed("auto/anthropic/claude-new", (row("morph", "auto", "auto", "2026-01-01", 32000),)) is None


@pytest.mark.parametrize("request_name,rows,expected", CASES, ids=[c[0] for c in CASES])
def test_match_routed(request_name, rows, expected):
    found = M.match_routed(request_name, tuple(rows))
    assert (found.provider_id, found.model_id, found.context_window) == expected


def test_name_key_folds_only_a_trailing_latest_tag():
    """`cpa/opus:latest` resolves like `opus-latest`."""
    assert M.name_key("cpa/opus:latest") == "opus-latest"
    assert M.name_key("OPUS:LATEST") == "opus-latest"
    assert M.name_key("openai/gpt-5.2:0731") == "gpt-5-2:0731"
    assert M.name_key("x:free") == "x:free"


def test_latest_in_the_middle_of_a_name_is_an_exact_name():
    rows = (row("openai", "gpt-latest-preview", "gpt", "2026-01-01", 100000),
            row("openai", "gpt-6", "gpt", "2026-05-01", 400000))
    assert M.match_routed("gpt-latest-preview", rows).model_id == "gpt-latest-preview"


@pytest.mark.parametrize("older,newer", [("2025-12-31", "2026-01"), ("2026-01", "2026-01-15"), ("2025", "2025-02")])
def test_release_dates_of_mixed_precision_compare_by_calendar(older, newer):
    """'2026-01' > '2025-12-31' holds by calendar, not by string order."""
    rows = (row("anthropic", "claude-x-1", "claude-x", older, 100000),
            row("anthropic", "claude-x-2", "claude-x", newer, 200000))
    assert M.match_routed("claude-x-latest", rows).model_id == "claude-x-2"


@pytest.mark.parametrize("model_name", ["GPT-5-HIGH", "gpt-5_high", "openai/GPT_5_HIGH"])
def test_effort_suffix_after_name_normalization(model_name):
    base = row("openai", "gpt-5", "gpt-5", "2026-01-01", 400000)
    assert M.match_routed(model_name, (base,)) is base
    assert M.family_candidates(model_name, (base,)) == [base]


def test_issuer_table_knows_openai_o_series_and_meta():
    assert M.issuer_rank(row("openai", "o3-mini", None, "2026-01-01", 1)) == 1
    assert M.issuer_rank(row("router", "o4-mini", None, "2026-01-01", 1)) == 0
    assert M.issuer_rank(row("meta", "llama-4", None, "2026-01-01", 1)) == 1


@pytest.mark.parametrize("name", ["qwen3.8-2.4t-a95b", "accounts/fireworks/models/qwen3p8-2p4t-a95b"])
def test_the_point_of_a_size_is_not_the_version_s(name):
    assert M.family_version(name) == ("qwen-2-4t-a95b", (3, 8))


def test_nvidia_makes_the_nemotrons_named_after_llama():
    assert M.makers("llama-3.1-nemotron-70b-instruct") == ("nvidia",)
    assert M.makers("llama-3.1-70b-instruct") == ("meta",)


# The catalog's qwen4-35b family as models.dev lists it (2026-12): the maker's
# row, resellers, and the family's own derivative rows.
QWEN4 = (
    row("alibaba", "qwen4-35b-a3b", "qwen", "2026-10-01", 262144),
    row("openrouter", "qwen/qwen4-35b-a3b", "qwen", "2026-10-01", 262144),
    row("openrouter", "qwen/qwen4-35b-a3b:tee", "qwen", "2026-10-01", 262144),
    row("prime", "qwen/qwen4-35b-a3b-fast", "qwen", "2026-10-01", 262144),
    row("kenari", "qwen4-35b-a3b-uncensored", "qwen", "2026-10-01", 262144),
    row("nano-gpt", "qwen/qwen4-35b-a3b-abliterated", "qwen", "2026-10-01", 262144),
    row("thinkingmachines", "Qwen/Qwen4-35B-A3B:peft:262144", "qwen", "2026-10-01", 262144),
    row("alibaba", "qwen4-max", "qwen", "2026-09-01", 262144),
    row("google", "gemma-3-27b-it", "gemma", "2025-03-12", 131072),
    row("alibaba", "qwen3.6-35b-a3b", "qwen", "2026-04-01", 262144),
    row("meta", "llama-4-scout", "llama", "2025-04-05", 10000000),
    row("meta", "llama-4-maverick", "llama", "2025-04-05", 1000000),
    row("acme", "foo-7b-coder", "foo", "2026-01-01", 32768),
)


@pytest.mark.parametrize("request_name,model_id", [
    # Short for the one family that extends it at a `-` boundary.
    ("qwen4-35b", "qwen4-35b-a3b"),
    ("Qwen/Qwen4-35B", "qwen4-35b-a3b"),
    # A finetune of it, by the name it is served under.
    ("qwen4-35b-unbound", "qwen4-35b-a3b"),
    # Finetune and quantization words cut the rest of the name.
    ("qwen4-35b-a3b-unbound-iqr-v4-df2", "qwen4-35b-a3b"),
    ("Qwen4-35B-A3B-Unbound-Radiance-IQR-V4-DFlash2", "qwen4-35b-a3b"),
    ("Qwen4-35B-A3B-heretic", "qwen4-35b-a3b"),
    ("Qwen3.6-35B-A3B-UD-Q4_K_XL", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-awq", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-nvfp4", "qwen3.6-35b-a3b"),
    ("Qwen3.6-35B-A3B-exl3-4.0bpw", "qwen3.6-35b-a3b"),
    ("Qwen3.6-35B-A3B-GGUF", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-iq4r", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-hi2", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-int4", "qwen3.6-35b-a3b"),
    ("qwen3.6-35b-a3b-fp8", "qwen3.6-35b-a3b"),
    # Ollama's `family:tag` spelling.
    ("qwen4:35b-a3b-q4_K_M", "qwen4-35b-a3b"),
    # A tuning word the catalog id lacks is dropped.
    ("Qwen3.6-35B-A3B-Instruct-abliterated", "qwen3.6-35b-a3b"),
    ("gemma-3-27b-it-qat", "gemma-3-27b-it"),
])
def test_match_family_finds_the_model_a_name_derives_from(request_name, model_id):
    found = M.match_family(request_name, QWEN4)
    assert found.model_id == model_id
    # The maker's row answers for the family, not a reseller's.
    assert found.provider_id in {"alibaba", "google"}


@pytest.mark.parametrize("request_name", [
    "llama-4",                 # scout and maverick: two models, no one family
    "llama-4-abliterated",
    "foo-7b",                  # the only extension is a variant, a different model
    "qwen",                    # no size or version: too vague to extend
    "qwen4",                   # qwen4-35b-a3b and qwen4-max
    "unbound-35b",             # nothing left before the finetune word
    "mistral-small-24b",       # unknown family
])
def test_match_family_ambiguous_or_unknown_is_none(request_name):
    assert M.match_family(request_name, QWEN4) is None


@pytest.mark.parametrize("request_name", ["qwen4-35b", "qwen4-35b-unbound", "Qwen3.6-35B-A3B-UD-Q4_K_XL"])
def test_family_matches_stay_out_of_routed_limits(request_name):
    """A finetune or a quantization keeps its base model's modalities, not
    its limits: `match_routed`, which limits come from, still does not know it."""
    assert M.match_routed(request_name, QWEN4) is None


@pytest.mark.parametrize("request_name,expected", [
    ("qwen4-35b-a3b", ("alibaba", "qwen4-35b-a3b")),
    ("qwen4-35b-a3b-uncensored", ("kenari", "qwen4-35b-a3b-uncensored")),
    ("qwen/qwen4-35b-a3b-abliterated", ("nano-gpt", "qwen/qwen4-35b-a3b-abliterated")),
])
def test_names_the_catalog_has_still_match_themselves(request_name, expected):
    found = M.match_routed(request_name, QWEN4)
    assert (found.provider_id, found.model_id) == expected
