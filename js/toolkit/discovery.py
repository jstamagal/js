"""Deterministic discovery and loading for turn-scoped tool surfaces."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .. import snippets
from .core import CatalogEntry, Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation, Row, outcome

DISCOVERY_TOOL_NAME = "tool_discovery"


def discovery_tool(surface: Any, listing: CatalogListing | None = None) -> Tool:
    """Build the eager discovery tool bound to one turn's lazy surface. With
    ``listing`` its description lists the whole catalog, so the model loads
    without searching; without it the description teaches the search."""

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
            # A turn runs a `call` as the named tool's own call
            # (`tool_calls.through_discovery`); only a call made outside a
            # turn's tool loop reaches the handler.
            if named == DISCOVERY_TOOL_NAME:
                return f'ERROR: {DISCOVERY_TOOL_NAME} cannot call itself; `call` names a loaded tool.'
            return f'ERROR: {named} was not run: `call` runs only in a model turn, as {named}\'s own call.'
        return await surface.discover_async(query=query, kind=kind, source=source, load=load, offset=offset)

    if listing is None:
        description = load_description(DISCOVERY_TOOL_NAME, flags=("searched",))
        empty_query = "; empty returns a compact index"
    else:
        flags = ("listed", "listed_mcp" if listing.servers else "listed_plain")
        description = snippets.substitute(load_description(DISCOVERY_TOOL_NAME, flags=flags),
                                          {"CATALOG": listing.text, "SERVERS": ", ".join(listing.servers)})
        empty_query = ""
    return Tool(
        DISCOVERY_TOOL_NAME,
        description,
        discover,
        {
            "query": {"type": "string", "description": load_parameter_description(
                'tool_discovery', 'query', EMPTY_QUERY=empty_query)},
            "offset": {"type": "integer", "minimum": 0, "description": load_parameter_description('tool_discovery', 'offset')},
            "kind": {"type": "string", "enum": ["native", "skill", "mcp"], "description": load_parameter_description('tool_discovery', 'kind')},
            "source": {"type": "string", "description": load_parameter_description('tool_discovery', 'source')},
            "load": {"type": "string", "description": load_parameter_description('tool_discovery', 'load')},
            "call": {"type": "string", "description": load_parameter_description('tool_discovery', 'call')},
            "arguments": {"type": "object", "description": load_parameter_description('tool_discovery', 'arguments')},
        },
        presentation=Presentation(key=("query",), row=discovery_row),
    )


# The most UTF-8 bytes a catalog's listing may take for tool_discovery's own
# description to hold it. 2 KiB is about 500 tokens, a dozen or so entries:
# less than the one or two searches it spares a model that would otherwise
# look for what to load. The description rides in the tool list, so a chat
# sends it once and the prompt cache holds it. A longer catalog keeps the
# search.
LISTED_CATALOG_MAX = 2048
# The most characters of one entry's description its listing line keeps.
_LISTED_SUMMARY_MAX = 120


@dataclass(frozen=True)
class CatalogListing:
    """A catalog short enough to list in full: one line per entry, and the
    MCP servers whose tools a search lists."""

    text: str
    servers: tuple[str, ...] = ()


def _one_line(description: str) -> str:
    """The first sentence of ``description``, on one line and at most
    `_LISTED_SUMMARY_MAX` characters."""
    text = " ".join(str(description).split())
    sentence = re.match(r"(.+?[.!?])(?:\s|$)", text)
    if sentence is not None:
        text = sentence.group(1)
    if len(text) <= _LISTED_SUMMARY_MAX:
        return text
    cut = text[:_LISTED_SUMMARY_MAX - 1].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def catalog_listing(entries: Iterable[CatalogEntry], servers: Iterable[str] = ()) -> CatalogListing | None:
    """``entries`` (and the MCP ``servers``) as tool_discovery's description
    lists them, or None when the catalog is empty or its listing passes
    `LISTED_CATALOG_MAX`."""
    lines = [f"- {item.name} ({item.id}): {_one_line(item.description)}" if item.loadable
             else f"- {item.name} ({item.id}, a status entry, not loadable): {_one_line(item.description)}"
             for item in entries]
    named = tuple(servers)
    if not lines and not named:
        return None
    text = "\n".join(lines)
    if len(text.encode("utf-8")) + len(", ".join(named).encode("utf-8")) > LISTED_CATALOG_MAX:
        return None
    return CatalogListing(text, named)


def listed_answer(query: str, kind: str, source: str, discovery_name: str) -> str:
    """The one line a listed catalog's search that found nothing answers
    with: the catalog is in the tool's description. An empty search with no
    filter asks for the index, which the description holds too."""
    query = str(query).strip()
    filters = [f"{name} {value!r}" for name, value in (("kind", str(kind).strip()), ("source", str(source).strip())) if value]
    if not query and not filters:
        return snippets.render("discovery-listed-index", DISCOVERY=discovery_name)
    asked = " with ".join(([repr(query)] if query else []) + ([" and ".join(filters)] if filters else []))
    return snippets.render("discovery-listed-miss", ASKED=asked, DISCOVERY=discovery_name)


def discovery_row(args: dict, text: str | None) -> Row:
    """`tool_discovery`'s row: what it loaded, or how many entries a search
    found."""
    load = str(args.get("load") or "").strip()
    query = str(args.get("query") or "").strip()
    called = str(args.get("call") or "").strip()
    about = (f"call {called}" if called else f"load {load}" if load
             else f"search {query}" if query else "index")
    if called and text is not None:
        return about, outcome(text)
    if text is None:
        return about, ""
    try:
        value = json.loads(text)
    except ValueError:
        # A skill comes back as its instructions.
        return about, "loaded" if load and not text.startswith("ERROR") else outcome(text)
    if isinstance(value, dict) and isinstance(value.get("loaded"), list):
        return about, "loaded " + ", ".join(str(name) for name in value["loaded"])
    if isinstance(value, dict) and isinstance(value.get("results"), list):
        total = value.get("total", len(value["results"]))
        return about, f"{total} found"
    return about, outcome(text)


def compact_result(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# A tool's definition as a message carries it: its name, description and
# parameters as one line of JSON, name first, so the model reads it the way a
# tool list gives it and `told_definitions` finds it again.
_DEFINITION_OPEN = "<tool_definition>"
_DEFINITION_CLOSE = "</tool_definition>"
_DEFINITION = re.compile(re.escape(_DEFINITION_OPEN) + r"(\{.*?\})" + re.escape(_DEFINITION_CLOSE))


def definition_block(definition: dict) -> str:
    """``definition`` ({"name", "description", "parameters"}) as the block a
    message carries it in."""
    ordered = {"name": definition["name"], "description": definition.get("description", ""),
               "parameters": definition.get("parameters", {})}
    return _DEFINITION_OPEN + json.dumps(ordered, ensure_ascii=False, separators=(",", ":")) + _DEFINITION_CLOSE


def told_definitions(messages: Iterable[dict]) -> dict[str, dict]:
    """The last definition of each tool the user messages in ``messages``
    carry (js's definition notes), by tool name: what the model knows of the
    tools its published list does not hold, or holds as they were. Replies
    and tool results are not read: a file that quotes a block is no note."""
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


# Intent vocabulary supplements metadata without changing tool schemas or policy.
_NATIVE_INTENTS = {
    "fetch": "download url http web",
    "terminal_snapshot": "screenshot image screen capture",
    "kernel": "jupyter notebook python ipython",
    "patch": "edit file modify replace patch",
    "write": "write file create save overwrite",
    "fs_search": "find files filename glob search directory",
    "task": "spawn agent delegate worker subagent",
    "terminal_session": "terminal shell interactive process kill stop terminate",
}

# Words that carry no search intent on their own. Without this a query like
# "install a package" matches almost every entry on the single letter "a".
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
    """Fold a simple plural to its singular: issues→issue, searches→search."""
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
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", word)
        spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
        parts = spaced.casefold().split()
        words += parts if len(parts) == 1 else [*parts, word.casefold()]
    return [_stem(token) for token in words if token not in _STOP_WORDS]


def search_tokens(text: str) -> set[str]:
    """The distinct terms of ``text``."""
    return set(tokenize(text))


def query_terms(query: str) -> set[str]:
    """Query terms that carry intent; stop words and single letters carry none."""
    return {token for token in search_tokens(query) if len(token) > 1}


def schema_search_text(schema: Any) -> str:
    """Property names and descriptions of a JSON schema, recursively."""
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


# Okapi BM25 parameters, the values Codex and pi use.
_BM25_K1 = 1.2
_BM25_B = 0.75
# A name match outweighs the same word in a long description: the name field
# scores separately and counts double.
_NAME_WEIGHT = 2.0


def _name_field(item: CatalogEntry) -> list[str]:
    intent = _NATIVE_INTENTS.get(item.name, "") if item.kind == "native" else ""
    return tokenize(f"{item.name} {intent}")


def _body_field(item: CatalogEntry) -> list[str]:
    return tokenize(f"{item.id} {item.source} {item.description} {item.search_text}")


def _bm25(fields: list[list[str]], terms: list[str]) -> list[float]:
    """Okapi BM25 score of each document in one field for ``terms``."""
    counts = [Counter(field) for field in fields]
    lengths = [len(field) for field in fields]
    average = sum(lengths) / len(fields) or 1.0
    scores = []
    for count, length in zip(counts, lengths):
        norm = _BM25_K1 * (1 - _BM25_B + _BM25_B * length / average)
        score = 0.0
        for term in terms:
            if count[term]:
                df = sum(1 for other in counts if term in other)
                idf = math.log(1 + (len(fields) - df + 0.5) / (df + 0.5))
                score += idf * count[term] * (_BM25_K1 + 1) / (count[term] + norm)
        scores.append(score)
    return scores


def ranked_entries(entries: Iterable[CatalogEntry], query: str) -> list[CatalogEntry]:
    """Entries matching ``query``, best score first, ties by id.

    The score is BM25 over the name (split on ``_`` and camelCase, plus the
    native intent words), weighted double, added to BM25 over the id, source,
    description and schema text. An empty query returns every entry by id.
    """
    items = list(entries)
    if not str(query).strip():
        return sorted(items, key=lambda item: item.id)
    terms = sorted(query_terms(query))
    # A query of nothing but stop words asks for nothing; return no matches
    # rather than the whole catalog.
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
    """Bound serialized UTF-8 bytes while retaining stable ids and pagination."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return 'ERROR: offset must be a non-negative integer'
    matches = ranked_entries(entries, query)
    searching = bool(str(query).strip())
    cap = 8192 if searching else 4096
    result: dict[str, Any] = {"results": [], "total": len(matches), "truncated": False}
    cursor = min(offset, len(matches))
    skipped = 0
    while cursor < len(matches):
        item = matches[cursor]
        row = {"id": item.id, "name": item.name, "kind": item.kind,
               "source": item.source, "loadable": item.loadable, "loaded": item.id in loaded}
        if searching or not item.loadable:
            row["description"] = item.description[:160 if item.loadable else 512]
        # Reserve room for pagination metadata even when identifiers are huge.
        if len(compact_result(row).encode("utf-8")) > cap - 256:
            skipped += 1
            cursor += 1
            continue
        candidate = {**result, "results": [*result["results"], row]}
        if len(compact_result(candidate).encode("utf-8")) > cap - 256 or len(result["results"]) >= 40:
            break
        result["results"].append(row)
        cursor += 1
    if skipped:
        result["omitted_oversized_entries"] = skipped
    if cursor < len(matches):
        result.update(truncated=True, next_offset=cursor)
    if not matches:
        result["hint"] = 'Browse with an empty query; narrow with kind or source.'
    return compact_result(result)
