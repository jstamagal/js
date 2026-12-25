"""The tool calls a model made, made fit to run and to record: aliases resolved, arguments repaired and canonical, a batch normalized."""

from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from . import snippets, tool_args
from .toolkit.core import Output, Page, ToolContext, ToolResult, compact_json, sorted_json
from .toolkit.registry import ToolRegistry


def _usable_tool_aliases(alias_map: dict[str, str], tool_names: set[str]) -> dict[str, str]:
    original_name_owners = {name.lower(): name for name in tool_names}
    reserved_names = {"tool_discovery"}
    return {
        canon: alias
        for canon, alias in alias_map.items()
        if canon in tool_names
        and (alias.lower() not in reserved_names or canon == alias.lower())
        and (original_name_owners.get(alias.lower()) in (None, canon))
    }


def resolve_alias_profile(
    settings: dict,
    model: str,
    provider_id: str | None,
    registry: ToolRegistry | None = None,
) -> dict[str, str]:
    """Pick the canonical->alias map for the first matching tool alias profile.

    Profiles live under ``[[TOOL_ALIASES]]`` in config; each entry has
    a ``match`` string or list of case-insensitive substrings tested against the
    model id and provider id, plus an ``aliases`` table mapping canonical tool
    names to the model-facing names. The first profile whose ``match`` hits
    wins. No profiles configured (the default) → empty map → default tool
    names. When a registry is provided, matching profiles with no usable
    aliases are skipped.
    """
    profiles = (settings or {}).get("TOOL_ALIASES")
    if not isinstance(profiles, list):
        return {}
    haystacks = [model.lower()]
    if provider_id:
        haystacks.append(str(provider_id).lower())
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        match = profile.get("match")
        if isinstance(match, str):
            match = [match]
        aliases = profile.get("aliases")
        if not isinstance(aliases, dict) or not isinstance(match, list):
            continue
        needles = [str(m).strip().lower() for m in match if str(m).strip()]
        if needles and any(n in h for n in needles for h in haystacks):
            alias_map = {str(k): str(v) for k, v in aliases.items() if str(v).strip()}
            if registry is not None:
                alias_map = _usable_tool_aliases(alias_map, set(registry.by_name))
                if not alias_map:
                    continue
            return alias_map
    return {}


def aliased_tool_specs(specs: list[dict], alias_map: dict[str, str]) -> list[dict]:
    """Rewrite outgoing tool schema names and descriptions per ``alias_map``.

    Each spec's function name is swapped for its alias, and backtick-wrapped
    canonical names inside every tool description are rewritten so the
    cross-references the model reads stay consistent. ``specs`` is returned
    untouched (same object) when ``alias_map`` is empty."""
    if not alias_map:
        return specs
    original_names = {
        fn_name
        for spec in specs
        if isinstance((fn := spec.get("function")), dict)
        and isinstance((fn_name := fn.get("name")), str)
    }
    usable_aliases = _usable_tool_aliases(alias_map, original_names)
    if not usable_aliases:
        return specs
    desc_subs = {f"`{canon}`": f"`{alias}`" for canon, alias in usable_aliases.items()}
    transformed: list[dict] = []
    for spec in specs:
        cloned = json.loads(json.dumps(spec))
        fn = cloned.get("function", {})
        name = fn.get("name")
        if name in usable_aliases:
            fn["name"] = usable_aliases[name]
        if desc := fn.get("description"):
            for needle, repl in desc_subs.items():
                desc = desc.replace(needle, repl)
            fn["description"] = desc
        transformed.append(cloned)
    return transformed


def canonical_tool_call_name(name: str, registry: ToolRegistry) -> str:
    tool = registry.resolve(name)
    if tool is not None:
        return tool.name
    # An unloaded lazy tool has no Tool object in this dispatch batch, but
    # its alias still maps to a canonical name; persisted history must
    # record the canonical, never a configured alias.
    return registry.aliases.get(str(name).strip().lower(), name)


@dataclass
class PendingToolCall:
    id: str
    name: str = ""
    arg_chunks: list[str] = field(default_factory=list)
    validation_error: str | None = None
    unavailable: bool = False
    # A tools.yaml argument ban matched; validation_error is the ERROR line.
    refused: bool = False
    called_name: str = ""
    # Position of the call in the model's batch, set by normalization: the
    # model can give two calls one id, and the position still tells them apart.
    source_index: int | None = None
    # What hooks and --json get as the result, when it is not the model's (`ToolOutput.told`).
    told: str | None = None
    # A text that is a JSON object as it stands, and that object.
    parsed: tuple[str, dict] | None = field(default=None, repr=False, compare=False)

    def arguments(self) -> str:
        return "".join(self.arg_chunks)

    def parsed_arguments(self) -> dict:
        """`tool_args.repair_jsonish` of its arguments."""
        raw = self.arguments()
        if self.parsed is None or self.parsed[0] != raw:
            return tool_args.repair_jsonish(raw)
        return self.parsed[1]

    def canonical_arguments(self) -> str:
        """`tool_args.canonical_tool_args` of its arguments."""
        raw = self.arguments()
        return raw if self.parsed is not None and self.parsed[0] == raw else tool_args.canonical_tool_args(raw)


@dataclass(frozen=True)
class _ToolBatchStats:
    received: int
    retained: int
    duplicate: int
    invalid: int
    # (name the model sent, published tool it was dispatched as) per call
    # whose proxy-cloaked name was repaired.
    repaired: tuple[tuple[str, str], ...] = ()


def _fitted(tool: Any, arguments: Any, schema: Any) -> tuple[Any, bool]:
    """``arguments`` as ``tool`` (None for one js does not know) takes them,
    and whether they are known to fit its schema already.

    Before validation, not after: a container or number the model serialized
    as a string is the right value in the wrong type, and rejecting it means
    the handler never runs (edit's `edits` and shell's timeout=15
    were unusable for this reason). A tool's own prepare_args runs first,
    mapping the shapes it accepts onto its schema. An undeclared `_`-named key
    (`_message`) is then dropped, not refused."""
    prepared = tool.prepare_args(arguments) if tool is not None and tool.prepare_args else arguments
    if tool is not None and tool.input_schema is None and tool_args.plainly_fits(prepared, schema):
        return prepared, True
    return tool_args.without_underscore_extras(tool_args.coerce_to_schema(prepared, schema), schema), False


def _scheduled_loads(calls: list[PendingToolCall], registry: ToolRegistry) -> set[str]:
    """The catalog ids the batch's tool_discovery calls load."""
    loads = set()
    for call in calls:
        if canonical_tool_call_name(call.name, registry) == "tool_discovery":
            with contextlib.suppress(ValueError):
                load = tool_args.repair_jsonish(call.arguments()).get("load")
                if isinstance(load, str):
                    loads.add(load)
    return loads


def normalize_tool_call_batch(
    calls: list[PendingToolCall],
    registry: ToolRegistry,
    context: ToolContext | None = None,
    used_ids: Iterable[str] = (),
) -> tuple[list[PendingToolCall], _ToolBatchStats]:
    """Canonicalize, deduplicate and validate one assistant batch. A call
    with the tool and arguments of one before it in the batch is answered by
    that one: it is dropped, not run twice. ``used_ids`` are those of the
    chat's calls so far: some servers number the calls of each reply from 0."""
    retained: list[PendingToolCall] = []
    seen: set[tuple[str, str]] = set()
    duplicate = invalid = 0
    repaired: list[tuple[str, str]] = []
    reserved_ids = {call.id for call in calls}
    assigned_ids = set(used_ids)
    for source_index, call in enumerate(calls):
        tool = registry.resolve(call.name)
        if tool is None and (repaired_name := registry.repaired_name(call.name)):
            tool = registry.resolve(repaired_name)
            repaired.append((call.name, repaired_name))
        canonical_name = tool.name if tool is not None else canonical_tool_call_name(
            call.name, registry
        )
        schema = tool.openai_spec()["function"]["parameters"] if tool is not None else None
        validation_error: str | None = None
        raw_args = call.arguments()
        whole = fits = False
        try:
            parsed, whole = tool_args.parsed(raw_args)
        except ValueError as exc:
            parsed = arguments = {}
            validation_error = f'could not parse arguments: {exc}'
        else:
            arguments, fits = _fitted(tool, parsed, schema)
        # The sorted form is only the duplicate key. History keeps the model's
        # own text: a server's prompt cache holds the tokens the model wrote,
        # and a replay with its keys reordered re-renders a different prefix.
        # Unparseable arguments are their own key: they all replay as {}.
        if len(calls) > 1:
            identity = (canonical_name, raw_args if validation_error is not None else sorted_json(arguments))
            if identity in seen:
                duplicate += 1
                continue
            seen.add(identity)
        as_sent = whole and arguments == parsed
        replay_args = raw_args if as_sent else compact_json(arguments)

        if tool is None and validation_error is None:
            validation_error = registry.unavailable_error(canonical_name)
            if _scheduled_loads(calls, registry) & {f"native:{canonical_name}", f"mcp:{canonical_name}"}:
                validation_error += ' A load in this same response cannot authorize a sibling call.'
        if validation_error is None and not fits:
            validation_error = tool_args.schema_error(arguments, schema, tool.schema_json if tool is not None else "")
        refused = False
        if validation_error is None and tool is not None:
            refusal = registry.argument_refusal(tool.name, arguments)
            if refusal is not None:
                validation_error, refused = refusal, True
        if validation_error is not None:
            invalid += 1

        # A second call under an id already given out gets the id with a
        # suffix no other call has, so each result answers one call.
        identifier = call.id
        if identifier in assigned_ids:
            taken = assigned_ids | reserved_ids
            identifier = next(name for n in itertools.count(2) if (name := f"{call.id}_{n}") not in taken)
        assigned_ids.add(identifier)
        retained.append(
            PendingToolCall(
                id=identifier,
                name=canonical_name,
                called_name=call.called_name or call.name,
                arg_chunks=[replay_args],
                validation_error=validation_error,
                unavailable=tool is None,
                refused=refused,
                source_index=source_index,
                parsed=(raw_args, parsed) if as_sent else None,
            )
        )

    return retained, _ToolBatchStats(
        received=len(calls),
        retained=len(retained),
        duplicate=duplicate,
        invalid=invalid,
        repaired=tuple(repaired),
    )


def _call_identity(arguments: str) -> str:
    """What the texts of the same arguments share; the text itself when it does not parse."""
    try:
        return sorted_json(tool_args.repair_jsonish(arguments))
    except ValueError:
        return arguments


# How many times in a row one call is made when its result tells the model so.
REPEAT_REMINDED_AT = frozenset({3, 5, 8})


@dataclass
class RepeatedCalls:
    """A turn's run of one tool call made again and again: the same tool with
    the same arguments, one call after another across its replies. A call
    reaching `REPEAT_REMINDED_AT` in a row gets a reminder with its result;
    the call itself always runs."""

    last: tuple[str, str] = ("", "")
    count: int = 0

    def reminder(self, name: str, arguments: str) -> str | None:
        """Count the call to ``name`` with ``arguments``; the reminder its
        result carries, or None."""
        last_name, last_arguments = self.last
        again = name == last_name and (arguments == last_arguments
                                       or _call_identity(arguments) == _call_identity(last_arguments))
        self.count = self.count + 1 if again else 1
        self.last = (name, arguments)
        if self.count not in REPEAT_REMINDED_AT:
            return None
        return snippets.render("repeated-tool-call", TOOL=name, COUNT=self.count)


def with_reminder(result: Any, reminder: str) -> Any:
    """``result`` with ``reminder`` after its text, of the kind it was."""
    if isinstance(result, ToolResult):
        return replace(result, blocks=[*result.blocks, {"type": "text", "text": reminder}])
    if isinstance(result, Page):
        return Page(result.page, result.lead, f"{result.tail}\n\n{reminder}")
    if not isinstance(result, str):
        return result
    text = f"{result}\n\n{reminder}" if result else reminder
    return Output(text) if isinstance(result, Output) else text


def truncated_tool_call_notice(reason: str, pending_calls: list[PendingToolCall]) -> str:
    names = sorted({pc.name or 'unknown' for pc in pending_calls})
    joined = ", ".join(names)
    suffix = f' for {joined}' if joined else ""
    return snippets.render('incomplete-tool-call', REASON=reason, TOOLS=suffix)


def rewritten_call(pc: PendingToolCall, arguments_json: str, registry: ToolRegistry) -> PendingToolCall:
    """``pc`` with the arguments an `on tool_call` handler rewrote it to. The
    rewrite is held to the same schema and argument bans as the model's own
    arguments; one that fails them refuses the call instead of running it.
    History keeps the model's arguments: only the dispatch sees these."""
    tool = registry.resolve(pc.name)
    if tool is None:
        return pc
    schema = tool.openai_spec()["function"]["parameters"]
    try:
        parsed = json.loads(arguments_json)
    except ValueError as exc:
        return replace(pc, validation_error=f"ERROR: rewritten arguments do not parse: {exc}", refused=True)
    arguments, fits = _fitted(tool, parsed, schema)
    problem = None if fits else tool_args.schema_error(arguments, schema, tool.schema_json)
    if problem is not None:
        return replace(pc, validation_error=f"ERROR: an on tool_call handler rewrote {tool.name} to invalid arguments: {problem}", refused=True)
    banned = registry.argument_refusal(tool.name, arguments)
    if banned is not None:
        return replace(pc, validation_error=banned, refused=True)
    return replace(pc, arg_chunks=[compact_json(arguments)])


def through_discovery(pc: PendingToolCall, registry: ToolRegistry,
                      context: ToolContext | None = None) -> PendingToolCall | None:
    """The call a tool_discovery call's `call` names, made fit to run as that
    tool's own call: its name and ``arguments`` validated, repaired and
    held to its argument bans as a direct call to it is. None when ``pc`` is
    no such call. A tool loaded mid-chat stays out of the published tool
    list (the prompt cache holds), so a model whose calls are held to that
    list reaches it this way. The id stays the model's, so the result
    answers the call the model made; history keeps that call as it was."""
    if pc.validation_error is not None or canonical_tool_call_name(pc.name, registry) != "tool_discovery":
        return None
    try:
        args = json.loads(pc.arguments())
    except ValueError:
        return None
    target = args.get("call") if isinstance(args, dict) else None
    if not isinstance(target, str) or not target.strip():
        return None
    target = target.strip()
    inner = args.get("arguments", {})
    problem = None
    if canonical_tool_call_name(target, registry) == "tool_discovery":
        problem = "ERROR: tool_discovery cannot call itself; `call` names a loaded tool."
    elif not isinstance(inner, dict):
        problem = f"ERROR: `arguments` must be the JSON object of {target}'s arguments."
    elif any(args.get(key) not in (None, "", 0) for key in ("query", "kind", "source", "load", "offset")):
        problem = "ERROR: `call` takes only `arguments`; search or load in a call of its own."
    if problem is not None:
        return replace(pc, validation_error=problem)
    (called,), _stats = normalize_tool_call_batch(
        [PendingToolCall(id=pc.id, name=target, arg_chunks=[compact_json(inner)])], registry, context)
    return replace(called, called_name=target, source_index=pc.source_index)
