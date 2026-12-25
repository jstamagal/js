from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from typing import Any

_EFFORT = r"-(off|low|med|medium|high|xhigh|max|minimal)$"
_TAIL = re.compile(r"[:@\[][^:@\[]*$")
_VARIANTS = {
    "mini", "nano", "super", "ultra", "lite", "image", "tts", "audio",
    "embedding", "embed", "rerank", "safety", "guard", "realtime", "vision",
    "omni", "fast", "highspeed", "ultraspeed", "preview", "experimental",
    "exp", "next", "coder", "coding", "pro", "flash", "max",
}


def name_key(value: str) -> str:
    """Catalog-comparable form of a model name. Of its tags only `:latest`,
    which routers and ollama write for `-latest`, is folded."""
    key = value.rsplit("/", 1)[-1].lower()
    if key.endswith(":latest"):
        key = key.removesuffix(":latest") + "-latest"
    return key.replace("_", "-").replace(".", "-")


def without_effort(value: str) -> str:
    return re.sub(_EFFORT, "", value)


def spellings(request: str, rows: tuple[Any, ...]) -> Iterator[str]:
    """The names (`name_key` form) the model ``request`` names may have among
    the catalog ``rows``, the likeliest first: as asked, an ollama
    `family:size` with a dash, without an effort suffix; then the same without
    each thing a route puts behind the name (`:cloud`, `[1m]`, `@date`), the
    last one first. The effort word stays when a row goes on from the name:
    with a `qwen3-max-preview` row, `qwen3-max` is not `qwen3` at max effort."""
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
    """The dated rows of the family and variant ``request`` names."""
    stem = without_effort(name_key(request)).replace("-latest", "")
    requested = set(stem.split("-"))
    numbered = re.search(r"\d", stem)

    def related(row: Any) -> bool:
        model = name_key(row.model_id)
        # A reseller's -latest row may carry its listing date, so an old alias looks newest.
        if not row.release_date or not row.context_window or model.endswith("-latest"):
            return False
        if (_VARIANTS & set(model.split("-"))) - requested:
            return False
        return (model == stem or model.startswith(stem + "-") or not numbered and (
            name_key(row.family or "") in (stem, "gpt-" + stem)
            or requested <= set(re.sub(r"\d+", "", model).split("-"))))

    return list(filter(related, rows))


# By the start of a model's name: its maker's models.dev provider ids, in the
# order their price is preferred. microsoft has no rows there.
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
    """The makers of the model ``name``, of catalog ``family``; () for a name that is no maker's."""
    key = name_key(name)
    # NVIDIA names its own after what they come from too: llama-3.1-nemotron-70b.
    names = ("nemotron" if "nemotron" in key else key, (family or "").lower())
    return next((MAKERS[start] for one in names for start in MAKERS if one.startswith(start)), ())


def issuer_rank(row: Any) -> int:
    """1 for the maker's own row, 0 for a reseller's."""
    provider = row.provider_id.lower()
    if providers := makers(row.model_id, row.family):
        return int(provider in providers)
    return int(name_key(row.model_id).startswith(provider + "-"))


# Spellings of one model that its own name does not give away, each group led
# by its catalog name. Both catalog rows of the first are named "DeepSeek V4.1
# Flash 1214"; the misspelt one is CLIProxyAPI's. Mistral Large 4 is named by
# its size on Hugging Face.
SAME_MODEL: tuple[tuple[str, ...], ...] = (
    ("deepseek-v4.1-flash", "deepseek-flash", "deepseek-flash-latest", "deepseek-v4.1-flash-1214",
     "deepseek-v4.1-1214", "deepeek-v4.1-1214", "deepseek-v4.1"),
    ("mistral-large-4", "mistral-large-4-1t-a52b"),
)
_SPELLINGS = {name_key(spelling): tuple(name_key(name) for name in group)
              for group in SAME_MODEL for spelling in group}


def same_model(request: str) -> tuple[str, ...]:
    """The name ``request`` asks for (`name_key` form), then its other
    spellings from `SAME_MODEL`."""
    key = name_key(request)
    # Mistral lists Z.ai's models as zai-glm-5-3.
    if makers(bare := key.removeprefix("zai-")):
        key = bare
    return (key, *(name for name in _SPELLINGS.get(key, ()) if name != key))


def _date(value: str | None) -> str:
    """``value`` as YYYY-MM-DD: a missing month or day counts as 01."""
    if not value:
        return ""
    year, month, day = (*value.split("-"), "01", "01")[:3]
    return f"{year:0>4}-{month:0>2}-{day:0>2}"


_DATE = re.compile(r"-(?:20\d\d-\d\d-\d\d|\d{3,})(?=-|$)")
# Fireworks writes a point as p, 5.3 as 5p3; that of a size like 2.4t is no version's.
_POINT = r"(?<=\d)(?:[.p](?=\d+[bt]\b)|(p)(?=\d))"
_VERSION = r"(?:(?<=-)v)?(?<!\d)(\d{1,2}(?:-\d{1,2})*)(?![\da-z,])"
# `:cloud` is Ollama's mark of a model that runs on its own servers.
_ROUTE_END = re.compile(r"(-latest|:cloud)$")


def family_version(name: str) -> tuple[str, tuple[int, ...]]:
    """The family a model belongs to, its name without version and date, and
    its version: `cpa/x/gpt-5.6-luna` is ("gpt-luna", (5, 6)) and
    `claude-haiku-4-5-20251001` ("claude-haiku", (4, 5)). () for no version."""
    key = same_model(re.sub(_POINT, lambda point: "-" if point[1] else ",", name.lower()))[0]
    key = _DATE.sub("", _ROUTE_END.sub("", _SPELLINGS.get(key, (key,))[0]))
    found = re.search(_VERSION, key)
    family = key if found is None else key[:found.start()] + "-" + key[found.end():]
    family = "-".join(filter(None, family.replace(",", "-").split("-")))
    return family, () if found is None else version_of(family, found[1])


def version_of(family: str, written: str) -> tuple[int, ...]:
    version = tuple(map(int, re.split("[.-]", written)))
    # xAI's 4.20 is 4.2: it came out before 4.3.
    return (4, 2) if family.startswith("grok") and version == (4, 20) else version


def plain_name(name: str) -> bool:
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
    """The maker's newest row; what decides between equals only has to be stable."""
    ranks = [(issuer_rank(row), _date(row.release_date)) for row in rows]
    best = max(ranks)
    return min((row for row, rank in zip(rows, ranks) if rank == best), key=lambda row: (
        -len(requested & set(name_key(row.model_id).split("-"))), len(row.model_id), row.provider_id, row.model_id))


def _select(pool: list[Any], requested: set[str]) -> Any:
    """The newest model of ``pool`` with the window most rows of it give, a
    maker's rows alone when they give one. On a tie the smaller window wins:
    too large delays compaction past what the provider accepts."""
    winner = _pick(pool, requested)
    voters = [row for row in pool if name_key(row.model_id) == name_key(winner.model_id) and row.context_window]
    if not voters:
        return winner
    top = max(map(issuer_rank, voters))
    counts = Counter(row.context_window for row in voters if issuer_rank(row) == top)
    window = min(counts, key=lambda size: (-counts[size], size))
    return _pick([row for row in voters if row.context_window == window], requested)


def match_routed(request: str, rows: tuple[Any, ...]) -> Any | None:
    """Catalog row for a routed model name.

    1. Rows whose name is the first of the request's `spellings` that any row
       has.
    2. A `-latest` request also draws the family, unless the maker has such a
       row with a window: a real id like `gpt-5.2-chat-latest` keeps its own
       limits when a newer sibling says otherwise.
    3. A name that only looks like a model and an effort (`qwen3-max`) is
       answered by the rows that go on from it (`qwen3-max-preview`).
    """
    key = name_key(request)
    stripped = without_effort(key)
    named: dict[str, list[Any]] = {}
    for row in rows:
        named.setdefault(name_key(row.model_id), []).append(row)
    pool = next((named[name] for name in spellings(request, rows) if name in named), [])
    if own := [row for row in pool if issuer_rank(row) and row.context_window]:
        pool = own
    elif stripped.endswith("-latest"):
        pool = pool + family_candidates(stripped, rows)
    pool = pool or (_extending(key, rows) if stripped != key else [])
    return _select(pool, set(stripped.replace("-latest", "").split("-"))) if pool else None


# Finetune and quantization words: from the first one on, the name labels a
# derivative, as in `Qwen3.6-35B-A3B-UD-Q4_K_XL`.
_DERIVATIVE = {
    "unbound", "abliterated", "uncensored", "heretic", "derestricted",
    "decensored", "jailbroken", "unfiltered", "ablated",
}
_PACKAGING = (
    r"(gguf|ggml|awq|gptq|exl\d|mlx|hqq|bnb|eetq|marlin|dwq|qat|ud|iqr|nvfp4|mxfp4|"
    r"bf16|fp\d+|f\d+|int\d+|q\d+|iq\d+[a-z]*|hi\d+|w\d+a\d+|\d+bit)"
)
_TUNING = {"instruct", "it", "chat", "hf"}


def _base_names(request: str) -> list[str]:
    """The model ``request`` derives from, then its name without the tuning
    words, which a catalog id may lack. A `:tag` reads as one more `-` word."""
    words = name_key(request).replace("-latest", "").replace(":", "-").split("-")
    end = next((index for index, word in enumerate(words)
                if word in _DERIVATIVE or re.fullmatch(_PACKAGING, word)), len(words))
    names = ("-".join(words[:end]), "-".join(word for word in words[:end] if word not in _TUNING))
    return [name for name in dict.fromkeys(names) if name]


def search_word(request: str) -> str:
    """The letters a catalog row must have in its id or family for
    `match_routed` or `match_family` to answer ``request`` with it; "" for a
    name that starts with a digit."""
    return re.match(r"[a-z]*", (_base_names(request) or [name_key(request)])[-1]).group()


def _extending_family(stem: str, keys: set[str]) -> str | None:
    """The one catalog name that extends ``stem``, as `qwen4-35b-a3b` extends
    `qwen4-35b`: every other one extends it in turn (`-fast`, `:tee`). None
    for two models (`llama-4-scout`, `llama-4-maverick`) and for a variant
    (`foo-7b-coder` is not `foo-7b`)."""
    longer = [key for key in keys if key.startswith(stem + "-")]
    base = min(longer, key=len, default="")
    variant = base[len(stem) + 1:].partition("-")[0] in _VARIANTS
    alone = all(key == base or key.startswith((base + "-", base + ":")) for key in longer)
    return base if base and alone and not variant and re.search(r"\d", stem) else None


def match_family(request: str, rows: tuple[Any, ...]) -> Any | None:
    """Catalog row for a name `match_routed` does not know, by the model it
    derives from or the one family it is short for; None when that is not
    clear. It gives the base model's row: use it for modalities (image
    input), not for the served window."""
    keys = {name_key(row.model_id) for row in rows}
    for stem in _base_names(request):
        name = stem if stem != name_key(request) and stem in keys else _extending_family(stem, keys)
        if name is not None:
            return match_routed(name, rows)
    return None
