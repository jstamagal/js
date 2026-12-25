"""The fs suite: the file tools' schemas wired to their handlers, and the
path-skill offer that read, edit and write results carry."""

from __future__ import annotations

import contextlib
import functools
import json
import os

from .core import Output, Page, Tool, each_part, for_model, is_image_marker
from .descriptions import load_description, load_parameter_description
from .file_search import fs_search
from .fs import edit, read, remove, write
from .presentation import Presentation


def _offering_path_skills(handler):
    """Wrap a file tool so a successful call on a file that matches a skill's
    ``paths:`` starts with that skill's one-time offer.

    The offer goes first because the runtime keeps the head of a result it
    clips; the offer is spent when made, so it must be delivered."""

    @functools.wraps(handler)
    def wrapped(*args, **kwargs):
        result = handler(*args, **kwargs)
        context, raw = kwargs.get("context"), kwargs.get("path")
        registry = None if context is None else context.tool_registry
        said = for_model(result)
        if not raw or registry is None or (said.startswith("ERROR") and not isinstance(said, Output)):
            return result
        reminder = registry.offer_path_skills(os.path.join(context.cwd, os.path.expanduser(str(raw))), context.cwd)
        return each_part(result, functools.partial(_after, f"{reminder}\n")) if reminder else result

    return wrapped


def _after(lead: str, result: str) -> str:
    """``result`` with ``lead`` before its text."""
    if isinstance(result, Page):
        return Page(result.page, lead + result.lead, result.tail)
    if is_image_marker(result):
        *marker, text = result.split("\t", 3)
        return Output("\t".join([*marker, lead + text]))
    return lead + result


def _one_edit(value: object) -> bool:
    return isinstance(value, dict) and all(isinstance(value.get(key), str) for key in ("oldText", "newText"))


def _prepare_edits(arguments: dict) -> dict:
    """`edit`'s arguments with the edits as a list, also from JSON in a
    string, from one object, and from `oldText` and `newText` beside the path."""
    args = dict(arguments)
    edits = args.get("edits")
    if isinstance(edits, str):
        with contextlib.suppress(ValueError):
            edits = json.loads(edits)
    if _one_edit(edits):
        edits = [edits]
    if _one_edit(args):
        edits = [*(edits if isinstance(edits, list) else []),
                 {"oldText": args.pop("oldText"), "newText": args.pop("newText")}]
    if edits is not None:
        args["edits"] = edits
    return args


def _parameter(tool: str, field: str, kind: str = "string") -> dict:
    return {"type": kind, "description": load_parameter_description(tool, field)}


def tools(*, result_wrapper=_offering_path_skills) -> tuple[Tool, ...]:
    return (
        Tool(
            "read",
            load_description("read"),
            result_wrapper(read),
            {
                "path": _parameter("read", "path"),
                "offset": _parameter("read", "offset", "number"),
                "limit": _parameter("read", "limit", "number"),
            },
            required=("path",),
            read_only=True,
            presentation=Presentation(note="range", result="file", counts="read"),
        ),
        Tool(
            "edit",
            load_description("edit"),
            result_wrapper(edit),
            {
                "path": _parameter("edit", "path"),
                "edits": {
                    **_parameter("edit", "edits", "array"),
                    "items": {
                        "type": "object",
                        "properties": {key: _parameter("edit", f"edits.items.{key}") for key in ("oldText", "newText")},
                        "required": ["oldText", "newText"],
                    },
                },
            },
            required=("path", "edits"),
            prepare_args=_prepare_edits,
            presentation=Presentation(note="edits", result="diff", counts="edit"),
        ),
        Tool(
            "write",
            load_description("write"),
            result_wrapper(write),
            {
                "path": _parameter("write", "path"),
                "content": _parameter("write", "content"),
            },
            required=("path", "content"),
            presentation=Presentation(body="content", body_is_file=True, note="lines", counts="edit"),
        ),
        Tool(
            "fs_search",
            load_description("fs_search"),
            fs_search,
            {
                "pattern": {"type": "string", "description": load_parameter_description('fs_search', 'pattern')},
                "path": {"type": "string", "description": load_parameter_description('fs_search', 'path')},
                "glob": {"type": "string", "description": load_parameter_description('fs_search', 'glob')},
                "output_mode": {"type": "string", "enum": ["files", "content", "files_with_matches", "count"], "default": "files_with_matches", "description": load_parameter_description('fs_search', 'output_mode')},
                # The handler also takes ripgrep's short spellings (-B/-A/-C/-n/-i and
                # `type`) through **rg_flags, but only the readable names are declared:
                # the schema is what the model reads, and declaring both doubled it.
                "before_context": {"type": "integer", "description": load_parameter_description('fs_search', 'before_context')},
                "after_context": {"type": "integer", "description": load_parameter_description('fs_search', 'after_context')},
                "context_lines": {"type": "integer", "description": load_parameter_description('fs_search', 'context_lines')},
                "show_line_numbers": {"type": "boolean", "default": True, "description": load_parameter_description('fs_search', 'show_line_numbers')},
                "case_insensitive": {"type": "boolean", "default": False, "description": load_parameter_description('fs_search', 'case_insensitive')},
                "file_type": {"type": "string", "description": load_parameter_description('fs_search', 'file_type')},
                "head_limit": {"type": "integer", "description": load_parameter_description('fs_search', 'head_limit')},
                "offset": {"type": "integer", "description": load_parameter_description('fs_search', 'offset')},
                "multiline": {"type": "boolean", "default": False, "description": load_parameter_description('fs_search', 'multiline')},
            },
            required=("pattern",),
            read_only=True,
            presentation=Presentation(key=("pattern",), counts="search"),
        ),
        Tool("remove", load_description("remove"), remove, {"path": {"type": "string", "description": load_parameter_description('remove', 'path')}}, required=("path",)),
    )
