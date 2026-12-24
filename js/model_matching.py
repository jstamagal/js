"""Match routed model names against dated models.dev catalog rows."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from typing import Any

_EFFORT = re.compile(r"-(off|low|med|medium|high|xhigh|max|minimal)$")
_TAIL = re.compile(r"[:@\[][^:@\[]*$")
_VARIANTS = {
    "mini", "nano", "super", "ultra", "lite", "image", "tts", "audio",
    "embedding", "embed", "rerank", "safety", "guard", "realtime", "vision",
    "omni", "fast", "highspeed", "ultraspeed", "preview", "experimental",
    "exp", "next", "coder", "coding", "pro", "flash", "max",
}


def name_key(value: str) -> str:
    """Catalog-comparable form of a model name: provider prefix dropped, lower
    case, `_` and `.` folded to `-`. A trailing `:latest` (ollama/router tag
    spelling) folds to `-latest`; any other `:tag` stays."""
    key = value.rsplit("/", 1)[-1].lower()
    if key.endswith(":latest"):
        key = key[: -len(":latest")] + "-latest"
    return key.replace("_", "-").replace(".", "-")


def without_effort(value: str) -> str:
    return _EFFORT.sub("", value)


def spellings(request: str, rows: tuple[Any, ...]) -> Iterator[str]:
    """The names (`name_key` form) the model ``request`` names may have among
    the catalog ``rows``, the likeliest first: as asked, an ollama
    `family:size` with a dash, without an effort suffix; then the same without
    each thing a route puts behind the name (`:cloud`, `[1m]`, `@date`), the
    last one first. A name that rows go on from is a model's own and has no
    effort suffix: with a `qwen3-max-preview` row, `qwen3-max` is not `qwen3`
    at max effort."""
    name, longer = name_key(request), None
    while name != longer:
        yield name
        if ":" in name:
            yield name.replace(":", "-")
        if (base := without_effort(name)) != name and not _extending(name, rows):
            yield base
        name, longer = _TAIL.sub("", name), name


def _extending(name: str, rows: tuple[Any, ...]) -> list[Any]:
    return [row for row in rows if name_key(row.model_id).startswith(name + "-")]


def family_candidates(request: str, rows: tuple[Any, ...]) -> list[Any]:
    """Keep family and variant identity before comparing release dates."""
    stem = without_effort(name_key(request)).replace("-latest", "")
    requested = set(stem.split("-"))
    matches = []
    for row in rows:
        if not row.release_date or not row.context_window:
            continue
        model = name_key(row.model_id)
        if model.endswith("-latest"):
            # An alias row (a reseller's `claude-opus-latest`) carries a
            # relist/refresh date, not a release date; it never competes.
            continue
        family = name_key(row.family or "")
        words = re.sub(r"\d+(?:-\d+)*", "", model)
        words = re.sub("-+", "-", words).strip("-")
        if not (
            family == stem or family == "gpt-" + stem
            or model == stem or model.startswith(stem + "-")
            or requested <= set(words.split("-"))
        ):
            continue
        if any(char.isdigit() for char in stem) and not (model == stem or model.startswith(stem + "-")):
            continue
        extra = (set(model.split("-")) & _VARIANTS) - requested
        if stem == "step":
            extra -= {"flash"}
        if extra:
            continue
        matches.append(row)
    return matches


# Who makes a model, by the start of its name: the models.dev provider ids
# that sell it first-hand, the one whose price a call is charged first.
MAKERS: dict[str, tuple[str, ...]] = {
    "claude": ("anthropic",), "gpt": ("openai",), "grok": ("xai",),
    "gemini": ("google",), "gemma": ("google",), "imagen": ("google",), "qwen": ("alibaba",),
    "deepseek": ("deepseek",), "minimax": ("minimax",), "mimo": ("xiaomi",),
    "nemotron": ("nvidia",), "step": ("stepfun",), "laguna": ("poolside",),
    "glm": ("zai", "zhipuai"), "kimi": ("moonshotai",), "mistral": ("mistral",),
    "codestral": ("mistral",), "o1": ("openai",), "o3": ("openai",), "o4": ("openai",),
    "llama": ("meta",), "phi": ("microsoft",), "command": ("cohere",), "muse": ("meta",),
}


def makers(name: str, family: str | None = None) -> tuple[str, ...]:
    """The models.dev providers that make the model ``name`` (or catalog
    ``family``) names, in the order their price is preferred; () when the name
    is no maker's."""
    model = name_key(name)
    family = (family or "").lower()
    for prefix, providers in MAKERS.items():
        if family.startswith(prefix) or model.startswith(prefix):
            return providers
    return ()


def issuer_rank(row: Any) -> int:
    """Prefer the model maker's catalog entry over reseller limits."""
    model = name_key(row.model_id)
    provider = row.provider_id.lower()
    providers = makers(model, row.family)
    if providers:
        return int(provider in providers)
    return int(model.startswith(provider + "-"))


# Spellings of one model that its own name does not give away, each group led
# by the model's catalog name. Checked against the models.dev catalog: the
# deepseek row of DeepSeek V4.1 Flash is `deepseek-flash`, opencode's is
# `deepseek-v4.1-flash`, and both are named "DeepSeek V4.1 Flash 1214";
# CLIProxyAPI routes it as `deepseek-flash-latest`, `deepseek-v4.1-1214` and,
# misspelt, `deepeek-v4.1-1214`; and `deepseek-v4.1` is it too, DeepSeek
# selling no other V4.1. Mistral Large 4 is named by its size on
# Hugging Face.
SAME_MODEL: tuple[tuple[str, ...], ...] = (
    ("deepseek-v4.1-flash", "deepseek-flash", "deepseek-flash-latest", "deepseek-v4.1-flash-1214",
     "deepseek-v4.1-1214", "deepeek-v4.1-1214", "deepseek-v4.1"),
    ("mistral-large-4", "mistral-large-4-1t-a52b"),
)
# A maker's name a reseller puts before the model's own: Mistral's `zai-glm-5-3`.
_MAKER_WORDS = ("zai-",)
_SPELLINGS = {name_key(spelling): tuple(name_key(name) for name in group)
              for group in SAME_MODEL for spelling in group}


def same_model(request: str) -> tuple[str, ...]:
    """Every catalog name (`name_key` form) of the model ``request`` names:
    the name as asked, route prefixes (`cpa/exp/free/`) and a maker word
    (`zai-`) dropped, then its other spellings from `SAME_MODEL`."""
    key = name_key(request)
    for word in _MAKER_WORDS:
        if key.startswith(word) and makers(key[len(word):]):
            key = key[len(word):]
    group = _SPELLINGS.get(key, ())
    return (key, *(name for name in group if name != key))


def _date(value: str | None) -> str:
    """A release date padded to YYYY-MM-DD so mixed precision compares right:
    `2026-01` is not newer than `2026-01-15`, and not older than `2025-12-31`."""
    if not value:
        return ""
    parts = value.split("-")
    year = parts[0].zfill(4)
    month = parts[1].zfill(2) if len(parts) > 1 else "01"
    day = parts[2].zfill(2) if len(parts) > 2 else "01"
    return f"{year}-{month}-{day}"


_DATE = re.compile(r"-(?:20\d\d-\d\d-\d\d|\d{3,})(?=-|$)")
_VERSION = re.compile(r"(?:(?<=-)v)?(?<!\d)(\d{1,2}(?:-\d{1,2})*)(?![\da-z])")
# What a route puts behind the name of a model it always serves the newest of,
# and Ollama's mark of one that runs on its own servers.
_ROUTE_END = re.compile(r"(-latest|:cloud)$")


def family_version(name: str) -> tuple[str, tuple[int, ...]]:
    """The family a model belongs to, its name without version and date, and
    its version: `cpa/x/gpt-5.6-luna` is ("gpt-luna", (5, 6)) and
    `claude-haiku-4-5-20251001` ("claude-haiku", (4, 5)). () for no version."""
    # Fireworks writes 5.3 as `5p3`.
    key = re.sub(r"(?<=\d)p(?=\d)", "-", same_model(name)[0])
    key = _DATE.sub("", _ROUTE_END.sub("", _SPELLINGS.get(key, (key,))[0]))
    found = _VERSION.search(key)
    if found is None:
        return key, ()
    words = (key[:found.start()] + "-" + key[found.end():]).split("-")
    family = "-".join(filter(None, words))
    return family, version_of(family, found[1])


def version_of(family: str, written: str) -> tuple[int, ...]:
    """The version ``written`` with dots or dashes, of a model of ``family``."""
    version = tuple(map(int, re.split("[.-]", written)))
    # xAI's 4.20 is 4.2: it came out before 4.3.
    return (4, 2) if family.startswith("grok") and version == (4, 20) else version


def plain_name(name: str) -> bool:
    """Whether a model's name has no date in it and is no `-latest`."""
    key = name_key(name)
    return not key.endswith("-latest") and _DATE.search(key) is None


def released(name: str, rows: tuple[Any, ...]) -> str:
    """When the model ``name`` came out, YYYY-MM-DD: its maker's date among the
    catalog ``rows``, else the earliest of a reseller's, else the date in the
    name as it is written there. "" for none of them."""
    key = name_key(name)
    dated = [row for row in rows if row.release_date and name_key(row.model_id) == key]
    if dated:
        best = max(map(issuer_rank, dated))
        return min(_date(row.release_date) for row in dated if issuer_rank(row) == best)
    found = _DATE.search(key)
    return found[0].strip("-") if found else ""


def _pick(rows: list[Any], requested: set[str]) -> Any:
    """Maker first, then newest, then the existing stable order."""
    top = max(issuer_rank(row) for row in rows)
    rows = [row for row in rows if issuer_rank(row) == top]
    newest = max(_date(row.release_date) for row in rows)
    rows = [row for row in rows if _date(row.release_date) == newest]
    return sorted(rows, key=lambda row: (
        -len(requested & set(name_key(row.model_id).split("-"))),
        len(row.model_id), row.provider_id, row.model_id,
    ))[0]


def _select(pool: list[Any], requested: set[str]) -> Any:
    """The row whose limits answer the request.

    The model is the maker's newest row (`_pick`). Its context window is then
    settled among every row in the pool that names that same model id:
    rows with no window abstain; among the rest the top issuer present votes
    alone (a maker's number is never outvoted by resellers); the most common
    window wins and a tie goes to the SMALLER one, because an over-estimated
    window makes compaction fire late and the provider reject the request,
    while an under-estimate only compacts a little early. With no maker row the
    majority among resellers is policy, not truth. The row returned carries
    that window (re-picked among the voters), so callers read it off the row.
    """
    winner = _pick(pool, requested)
    claim_id = name_key(winner.model_id)
    voters = [row for row in pool if name_key(row.model_id) == claim_id and row.context_window]
    if not voters:
        return winner
    top = max(issuer_rank(row) for row in voters)
    voters = [row for row in voters if issuer_rank(row) == top]
    counts = Counter(row.context_window for row in voters)
    most = max(counts.values())
    window = min(value for value, count in counts.items() if count == most)
    return _pick([row for row in voters if row.context_window == window], requested)


def match_routed(request: str, rows: tuple[Any, ...]) -> Any | None:
    """Catalog row for a routed model name.

    1. Rows whose name is the first of the request's `spellings` that any row
       has. If the maker has such a row with a window, it answers alone: a
       real id like `gpt-5.2-chat-latest` keeps its own limits even when a
       newer sibling or a reseller relist says otherwise.
    2. A `-latest` request also draws the family (newest release) and lets
       reseller rows of the exact name compete, maker first.
    3. A name that only looks like a model and an effort (`qwen3-max`) is
       answered by the rows that go on from it (`qwen3-max-preview`).
    """
    key = name_key(request)
    stripped = without_effort(key)
    requested = set(stripped.replace("-latest", "").split("-"))
    keys = [name_key(row.model_id) for row in rows]
    pool: list[Any] = []
    for name in spellings(request, rows):
        if name in keys:
            pool = [row for row, held in zip(rows, keys, strict=True) if held == name]
            break
    maker_exact = [row for row in pool if issuer_rank(row) == 1 and row.context_window]
    if maker_exact:
        return _select(maker_exact, requested)
    if stripped.endswith("-latest"):
        pool += [row for row in family_candidates(stripped, rows) if not any(row is seen for seen in pool)]
    if not pool and stripped != key:
        pool = _extending(key, rows)
    return _select(pool, requested) if pool else None


# Words a finetuner or a quantizer puts after the base model's name. From the
# first of them on, the name labels the derivative, not the model:
# `qwen4-35b-a3b-unbound-iqr-v4-df2` is qwen4-35b-a3b, `Qwen3.6-35B-A3B-UD-Q4_K_XL`
# is qwen3.6-35b-a3b.
_DERIVATIVE = {
    "unbound", "abliterated", "uncensored", "heretic", "derestricted",
    "decensored", "jailbroken", "unfiltered", "ablated",
}
_PACKAGING = re.compile(
    r"(gguf|ggml|awq|gptq|exl\d|mlx|hqq|bnb|eetq|marlin|dwq|qat|ud|iqr|nvfp4|mxfp4|"
    r"bf16|fp\d+|f\d+|int\d+|q\d+|iq\d+[a-z]*|hi\d+|w\d+a\d+|\d+bit)"
)
# Tuning labels a catalog id may or may not carry: dropped when the name
# without them is what the catalog knows.
_TUNING = {"instruct", "it", "chat", "hf"}


def _base_names(request: str) -> list[str]:
    """``request`` cut back to the model it derives from: everything from the
    first finetune or quantization word on dropped, then also the tuning words.
    A `:tag` (ollama spelling) reads as one more `-` word."""
    words = name_key(request).replace("-latest", "").replace(":", "-").split("-")
    for index, word in enumerate(words):
        if word in _DERIVATIVE or _PACKAGING.fullmatch(word):
            words = words[:index]
            break
    names = ["-".join(words)]
    plain = [word for word in words if word not in _TUNING]
    if plain != words:
        names.append("-".join(plain))
    return [name for name in names if name]


def search_word(request: str) -> str:
    """The letters a catalog row must have in its id or family for
    `match_routed` or `match_family` to answer ``request`` with it: the first
    ones of the model's name, "" for a name that starts with a digit."""
    return re.match(r"[a-z]*", (_base_names(request) or [name_key(request)])[-1]).group()


def _extending_family(stem: str, keys: set[str]) -> str | None:
    """The one catalog name that extends ``stem`` at a `-` boundary, as
    `qwen4-35b-a3b` extends `qwen4-35b`: the shortest such name, when every
    other one extends it in turn (its own `-fast`, `:tee`, `-abliterated`
    rows). Two names that do not extend each other (`llama-4-scout`,
    `llama-4-maverick` for `llama-4`) are two models: None. So is a name whose
    next word is a variant (`foo-7b-coder` is not `foo-7b`)."""
    if not any(char.isdigit() for char in stem):
        return None
    longer = sorted((key for key in keys if key.startswith(stem + "-")), key=len)
    if not longer:
        return None
    base = longer[0]
    if base[len(stem) + 1:].split("-", 1)[0] in _VARIANTS:
        return None
    if all(key == base or key.startswith((base + "-", base + ":")) for key in longer):
        return base
    return None


def match_family(request: str, rows: tuple[Any, ...]) -> Any | None:
    """Catalog row for a name `match_routed` does not know, by the model it
    derives from or the one family it is short for.

    For what a model can take (image input), not for its limits: a finetune
    or a quantization keeps the base model's modalities, while its served
    window is its own. The name is cut back by `_base_names`
    (`qwen4-35b-unbound` -> `qwen4-35b`); a cut name the catalog has answers
    through `match_routed`, else the one catalog family that extends it
    (`qwen4-35b` -> `qwen4-35b-a3b`). Ambiguous or unknown: None.
    """
    keys = {name_key(row.model_id) for row in rows}
    for stem in _base_names(request):
        name = stem if stem != name_key(request) and stem in keys else _extending_family(stem, keys)
        if name is not None:
            return match_routed(name, rows)
    return None
