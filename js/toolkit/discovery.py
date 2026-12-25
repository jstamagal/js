from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from .core import CatalogEntry, Tool, ToolContext, sorted_json
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation

DISCOVERY_TOOL_NAME = "tool_discovery"


def discovery_tool(surface: Any) -> Tool:
    async def discover(
        query: str = "",
        kind: str = "",
        source: str = "",
        load: str = "",
        offset: int = 0,
        call: str = "",
        arguments: dict | None = None,
        context: ToolContext | None = None,
    ) -> str:
        named = str(call).strip()
        if named:
            # A turn's loop runs `call` itself; this handler sees only calls made outside a turn.
            if named == DISCOVERY_TOOL_NAME:
                return f'ERROR: {DISCOVERY_TOOL_NAME} cannot call itself; `call` names a loaded tool.'
            return f'ERROR: {named} was not run: `call` runs only in a model turn, as {named}\'s own call.'
        return await surface.discover_async(query=query, kind=kind, source=source, load=load, offset=offset)

    return Tool(
        DISCOVERY_TOOL_NAME,
        load_description(DISCOVERY_TOOL_NAME),
        discover,
        {
            "query": {"type": "string", "description": load_parameter_description('tool_discovery', 'query')},
            "offset": {"type": "integer", "minimum": 0, "description": load_parameter_description('tool_discovery', 'offset')},
            "kind": {"type": "string", "enum": ["native", "skill", "mcp"], "description": load_parameter_description('tool_discovery', 'kind')},
            "source": {"type": "string", "description": load_parameter_description('tool_discovery', 'source')},
            "load": {"type": "string", "description": load_parameter_description('tool_discovery', 'load')},
            "call": {"type": "string", "description": load_parameter_description('tool_discovery', 'call')},
            "arguments": {"type": "object", "description": load_parameter_description('tool_discovery', 'arguments')},
        },
        presentation=Presentation(key=("query",)),
    )


# One line of JSON, name first; told_definitions parses it back out of messages.
_DEFINITION_OPEN = "<tool_definition>"
_DEFINITION_CLOSE = "</tool_definition>"
_DEFINITION = re.compile(re.escape(_DEFINITION_OPEN) + r"(\{.*?\})" + re.escape(_DEFINITION_CLOSE))


def definition_block(definition: dict) -> str:
    ordered = {"name": definition["name"], "description": definition.get("description", ""),
               "parameters": definition.get("parameters", {})}
    return _DEFINITION_OPEN + json.dumps(ordered, ensure_ascii=False, separators=(",", ":")) + _DEFINITION_CLOSE


def told_definitions(messages: Iterable[dict]) -> dict[str, dict]:
    """Only user messages count; a block quoted in a tool result is no definition."""
    told: dict[str, dict] = {}
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        texts = ([content] if isinstance(content, str) else
                 [part.get("text") for part in content if isinstance(part, dict)]
                 if isinstance(content, list) else [])
        for text in texts:
            if not isinstance(text, str) or _DEFINITION_OPEN not in text:
                continue
            for match in _DEFINITION.finditer(text):
                try:
                    definition = json.loads(match.group(1))
                except ValueError:
                    continue
                if isinstance(definition, dict) and isinstance(definition.get("name"), str):
                    told[definition["name"]] = definition
    return told


_NATIVE_INTENTS = {
    "fetch": "download url http web",
    "terminal_snapshot": "screenshot image screen capture",
    "kernel": "jupyter notebook python ipython",
    "edit": "edit file modify replace patch",
    "write": "write file create save overwrite",
    "fs_search": "find files filename glob search directory",
    "task": "spawn agent delegate worker subagent",
    "terminal_session": "terminal shell interactive process kill stop terminate",
}

# Without this, common words such as 'a' match nearly all entries.
_STOP_WORDS = frozenset({
    "a", "about", "an", "and", "any", "are", "as", "at", "be", "been", "but",
    "by", "can", "could", "did", "do", "does", "for", "from", "had", "has",
    "have", "how", "i", "if", "in", "into", "is", "it", "its", "me", "my",
    "no", "not", "of", "on", "or", "our", "should", "so", "some", "such",
    "than", "that", "the", "their", "them", "then", "there", "these", "they",
    "this", "those", "to", "up", "was", "we", "were", "what", "when", "where",
    "which", "who", "why", "will", "with", "would", "you", "your",
})


def _stem(term: str) -> str:
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 4 and term.endswith(("ches", "shes", "sses", "xes", "zes")):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


def tokenize(text: str) -> list[str]:
    """Stemmed terms of ``text`` in order, stop words dropped.

    Splits at camelCase boundaries, underscores and punctuation, so ``kill``
    never matches inside ``skill`` and ``browserProbe`` reads as two words.
    A camelCase word also stays whole after its parts, so ``GitHub`` matches
    ``github``.
    """
    words: list[str] = []
    for word in re.findall(r"[^\W_]+", str(text)):
        folded = word.casefold()
        if word[1:].islower() or folded == word:
            words.append(folded)
            continue
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", word)
        spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
        parts = spaced.casefold().split()
        words += parts if len(parts) == 1 else [*parts, folded]
    return [_stem(token) for token in words if token not in _STOP_WORDS]


def search_tokens(text: str) -> set[str]:
    return set(tokenize(text))


def schema_search_text(schema: Any) -> str:
    parts: list[str] = []

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if isinstance(node.get("description"), str):
            parts.append(node["description"])
        properties = node.get("properties")
        if isinstance(properties, dict):
            for name, child in properties.items():
                parts.append(str(name))
                walk(child)
        walk(node.get("items"))
        for key in ("anyOf", "oneOf", "allOf"):
            variants = node.get(key)
            if isinstance(variants, list):
                for variant in variants:
                    walk(variant)

    walk(schema)
    return " ".join(part for part in parts if part.strip())


_BM25_K1 = 1.2
_BM25_B = 0.75
_NAME_WEIGHT = 2.0


def _name_field(item: CatalogEntry) -> str:
    intent = _NATIVE_INTENTS.get(item.name, "") if item.kind == "native" else ""
    return f"{item.name} {intent}"


def _body_field(item: CatalogEntry) -> str:
    return f"{item.id} {item.source} {item.description} {item.search_text} {schema_search_text(item.schema)}"


@lru_cache(maxsize=256)
def _term_counts(text: str) -> Counter[str]:
    """Two texts per entry: past 128 entries a repeated search hits nothing. Full, about a
    megabyte."""
    return Counter(tokenize(text))


def _bm25(fields: list[str], terms: list[str]) -> list[float]:
    counts = [_term_counts(field) for field in fields]
    lengths = [count.total() for count in counts]
    average = sum(lengths) / len(fields) or 1.0
    idf = {}
    for term in terms:
        df = sum(1 for count in counts if term in count)
        idf[term] = math.log(1 + (len(fields) - df + 0.5) / (df + 0.5))
    scores = []
    for count, length in zip(counts, lengths):
        norm = _BM25_K1 * (1 - _BM25_B + _BM25_B * length / average)
        score = 0.0
        for term in terms:
            if count[term]:
                score += idf[term] * count[term] * (_BM25_K1 + 1) / (count[term] + norm)
        scores.append(score)
    return scores


def ranked_entries(entries: Iterable[CatalogEntry], query: str) -> list[CatalogEntry]:
    items = list(entries)
    if not str(query).strip():
        return sorted(items, key=lambda item: item.id)
    terms = sorted(term for term in search_tokens(query) if len(term) > 1)
    # A query of only stop words matches nothing, unlike an empty query.
    if not terms or not items:
        return []
    names = _bm25([_name_field(item) for item in items], terms)
    bodies = _bm25([_body_field(item) for item in items], terms)
    ranked = [
        (_NAME_WEIGHT * name + body, item)
        for name, body, item in zip(names, bodies, items)
        if name + body > 0
    ]
    return [item for _, item in sorted(ranked, key=lambda pair: (-pair[0], pair[1].id))]


def catalog_result(entries: Iterable[CatalogEntry], query: str, loaded: set[str], offset: int = 0) -> str:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return 'ERROR: offset must be a non-negative integer'
    matches = ranked_entries(entries, query)
    searching = bool(str(query).strip())
    cap = 8192 if searching else 4096
    result: dict[str, Any] = {"results": [], "total": len(matches), "truncated": False}
    size = len(sorted_json(result).encode("utf-8"))
    cursor = min(offset, len(matches))
    skipped = 0
    while cursor < len(matches):
        item = matches[cursor]
        row = {"id": item.id, "name": item.name, "kind": item.kind,
               "source": item.source, "loadable": item.loadable, "loaded": item.id in loaded}
        if searching or not item.loadable:
            row["description"] = item.description[:160 if item.loadable else 512]
        # Rows over the budget are skipped; 256 bytes stay free for pagination metadata.
        row_size = len(sorted_json(row).encode("utf-8"))
        if row_size > cap - 256:
            skipped += 1
            cursor += 1
            continue
        size += row_size + bool(result["results"])
        if size > cap - 256 or len(result["results"]) >= 40:
            break
        result["results"].append(row)
        cursor += 1
    if skipped:
        result["omitted_oversized_entries"] = skipped
    if cursor < len(matches):
        result.update(truncated=True, next_offset=cursor)
    if not matches:
        result["hint"] = 'Browse with an empty query; narrow with kind or source.'
    return sorted_json(result)
