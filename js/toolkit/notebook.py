"""Jupyter notebooks: `read` shows an .ipynb as cells, `notebook_edit` changes
one cell by id.

A cell's id is its nbformat `id`; a notebook older than nbformat 4.5 has none,
and its cells are initially named `cell-N` by 0-based index. Editing persists
those ids and upgrades an older nbformat 4 notebook to 4.5. The notebook view records a
read of the file (path and content hash) but no line coverage: `patch` on the
raw JSON still needs a ranged `read` of the lines it edits.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .file_bytes import (
    detect_line_ending,
    hash_bytes,
    normalize_line_endings,
    read_regular_bytes,
)
from .presentation import Presentation
from .reads import require_read
from .sanitize import int_or_default

EDIT_MODES = ("replace", "insert", "delete")
CELL_TYPES = ("code", "markdown", "raw")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Characters of one output's text shown per shown line.
_CHARS_PER_LINE = 200


class NotebookError(Exception):
    """The file is not a notebook js can edit. The message is one line."""


def _load(data: bytes) -> dict:
    try:
        notebook = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NotebookError(f"not valid notebook JSON: {exc}") from exc
    if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
        raise NotebookError("not a notebook: no cells list")
    if not all(isinstance(cell, dict) for cell in notebook["cells"]):
        raise NotebookError("not a notebook: a cell is not an object")
    return notebook


def _text(value: Any) -> str:
    if isinstance(value, list):
        return "".join(str(part) for part in value)
    return "" if value is None else str(value)


def cell_ids(cells: list[dict]) -> list[str]:
    """Each cell's id, with unique synthetic names reserved around native ids."""
    taken = {cell["id"] for cell in cells if isinstance(cell.get("id"), str) and cell["id"]}
    ids: list[str] = []
    for index, cell in enumerate(cells):
        cell_id = cell.get("id")
        if not isinstance(cell_id, str) or not cell_id:
            base = f"cell-{index}"
            cell_id = base
            suffix = 1
            while cell_id in taken:
                cell_id = f"{base}-{suffix}"
                suffix += 1
            taken.add(cell_id)
        ids.append(cell_id)
    return ids


def find_cell(cells: list[dict], cell_id: str) -> int | None:
    """The index of the cell under the same ids shown by `read`."""
    wanted = str(cell_id)
    ids = cell_ids(cells)
    if wanted in ids:
        return ids.index(wanted)
    wanted = wanted.strip()
    return ids.index(wanted) if wanted in ids else None


def _language(notebook: dict) -> str:
    metadata = notebook.get("metadata") if isinstance(notebook.get("metadata"), dict) else {}
    info = metadata.get("language_info") if isinstance(metadata.get("language_info"), dict) else {}
    spec = metadata.get("kernelspec") if isinstance(metadata.get("kernelspec"), dict) else {}
    return str(info.get("name") or spec.get("language") or "")


def _clip(text: str, max_lines: int) -> list[str]:
    lines = _ANSI.sub("", text).rstrip("\n").splitlines()
    shown = [line if len(line) <= _CHARS_PER_LINE else line[:_CHARS_PER_LINE] + " [...]"
             for line in lines[:max_lines]]
    if len(lines) > max_lines:
        shown.append(f"[+{len(lines) - max_lines} more lines]")
    return shown


def _size(payload: Any, mime: str) -> str:
    if mime == "application/json" or mime.endswith("+json"):
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    else:
        text = _text(payload)
        size = len(text.encode("utf-8"))
        binary = mime.startswith(("image/", "audio/", "video/")) and mime != "image/svg+xml"
        if binary or mime in {"application/pdf", "application/octet-stream"}:
            with contextlib.suppress(ValueError):
                size = len(base64.b64decode("".join(text.split()), validate=True))
    return f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"


def summarize_output(output: dict, max_lines: int) -> list[str]:
    """One output as a heading line and at most ``max_lines`` indented lines of text."""
    kind = str(output.get("output_type", "output"))
    if kind == "stream":
        lines = _clip(_text(output.get("text")), max_lines)
        return [f"{output.get('name', 'stream')}:", *(f"  {line}" for line in lines)]
    if kind == "error":
        head = f"error {output.get('ename', '')}: {_ANSI.sub('', str(output.get('evalue', '')))}"
        return [head.rstrip(": ")]
    data = output.get("data") if isinstance(output.get("data"), dict) else {}
    others = [f"{mime} ({_size(payload, mime)})" for mime, payload in data.items() if mime != "text/plain"]
    label = kind if kind != "execute_result" else "result"
    heading = f"{label}: " + ", ".join(["text/plain", *others] if "text/plain" in data else others)
    lines = _clip(_text(data.get("text/plain")), max_lines) if "text/plain" in data else []
    return [heading.rstrip(": ") + (":" if lines else ""), *(f"  {line}" for line in lines)]


def render(notebook: dict, path: Path, content_hash: str, max_lines: int) -> str:
    """The notebook as the `read` tool shows it."""
    cells = notebook["cells"]
    language = _language(notebook)
    version = f"nbformat {notebook.get('nbformat', '?')}.{notebook.get('nbformat_minor', '?')}"
    about = ", ".join(part for part in (language, version) if part)
    count = f"{len(cells)} cell" + ("" if len(cells) == 1 else "s")
    out = [f"{path}: notebook, {count} ({about}), hash {content_hash}"]
    for index, (cell, cell_id) in enumerate(zip(cells, cell_ids(cells))):
        kind = str(cell.get("cell_type", "code"))
        head = f"[cell {index} id={cell_id} {kind}"
        if kind == "code":
            count_value = cell.get("execution_count")
            head += f" [{count_value if count_value is not None else ' '}]"
        out.append("")
        out.append(head + "]")
        source = _text(cell.get("source"))
        out.append(source if source else "(empty)")
        outputs = cell.get("outputs") if isinstance(cell.get("outputs"), list) else []
        if outputs:
            out.append(f"[outputs of {cell_id}]")
            for output in outputs:
                if isinstance(output, dict):
                    out.extend(f"  {line}" for line in summarize_output(output, max_lines))
    return "\n".join(out)


def read_view(target: Path, context: ToolContext) -> str | None:
    """The `read` result for an .ipynb read without a range, or None when the
    file is not a notebook (it is then read as text)."""
    try:
        size = target.stat().st_size
        if size > context.max_file_bytes:
            return (f"ERROR: {target} is {size} bytes, over FILE_BYTES_MAX ({context.max_file_bytes}); "
                    f"read a line range of its raw JSON instead.")
        data = read_regular_bytes(target)
    except OSError as exc:
        return f"ERROR: {exc}"
    try:
        notebook = _load(data)
    except NotebookError:
        return None
    content_hash = hash_bytes(data)
    context.reads.remember(target, content_hash, whole_file=False)
    context.reads.remember_content(target, content_hash, data)
    max_lines = int_or_default(context.notebook_output_lines, 10, minimum=0)
    return render(notebook, target, content_hash, max_lines)


def _indent(text: str) -> int:
    """The indent of the notebook's JSON, as Jupyter wrote it (1 by default)."""
    match = re.match(r"\s*\{[ \t]*\r?\n([ \t]+)\S", text)
    return len(match.group(1)) if match else 1


def _source_value(text: str, as_list: bool) -> str | list[str]:
    return text.splitlines(keepends=True) if as_list else text


def _new_cell(cell_type: str, source: str | list[str], cell_id: str | None) -> dict:
    cell: dict[str, Any] = {"cell_type": cell_type}
    if cell_type == "code":
        cell["execution_count"] = None
    if cell_id is not None:
        cell["id"] = cell_id
    cell["metadata"] = {}
    if cell_type == "code":
        cell["outputs"] = []
    cell["source"] = source
    return cell


def _retype(cell: dict, cell_type: str) -> None:
    cell["cell_type"] = cell_type
    if cell_type == "code":
        cell.pop("attachments", None)
        cell.setdefault("execution_count", None)
        cell.setdefault("outputs", [])
    else:
        cell.pop("execution_count", None)
        cell.pop("outputs", None)


def notebook_edit(
    file_path: str,
    cell_id: str | None = None,
    new_source: str | None = None,
    cell_type: str | None = None,
    edit_mode: str | None = "replace",
    context: ToolContext | None = None,
) -> str:
    assert context is not None
    mode = str(edit_mode or "replace").strip().lower()
    if mode not in EDIT_MODES:
        return f"ERROR: edit_mode must be one of {', '.join(EDIT_MODES)}"
    kind = str(cell_type or "").strip().lower() or None
    if kind is not None and kind not in CELL_TYPES:
        return f"ERROR: cell_type must be one of {', '.join(CELL_TYPES)}"
    if mode == "insert" and kind is None:
        return "ERROR: cell_type is required to insert a cell"
    if mode != "delete" and new_source is None:
        return f"ERROR: new_source is required to {mode} a cell"
    if mode != "insert" and not cell_id:
        return f"ERROR: cell_id is required to {mode} a cell"
    if not file_path:
        return "ERROR: file_path is required"
    target = context.resolve_path(file_path, write=True)
    if target.suffix.lower() != ".ipynb":
        return f"ERROR: {target} is not an .ipynb notebook; edit other files with patch or write"
    with context.editing(target):
        return _edit_notebook(context, target, cell_id, new_source, kind, mode)


def _edit_notebook(context: ToolContext, target: Path, cell_id: str | None, new_source: str | None,
                   kind: str | None, mode: str) -> str:
    if not target.is_file():
        return f"ERROR: no such notebook: {target}"
    try:
        data = read_regular_bytes(target)
    except OSError as exc:
        return f"ERROR: {exc}"
    current_hash = hash_bytes(data)
    guard = require_read(context, target, f"{mode} a cell of it", content_hash=current_hash)
    if context.notebook_require_read and guard:
        return guard
    try:
        notebook = _load(data)
    except NotebookError as exc:
        return f"ERROR: {target}: {exc}"
    cells: list[dict] = notebook["cells"]
    index = None
    if cell_id:
        index = find_cell(cells, cell_id)
        if index is None:
            ids = cell_ids(cells)
            listing = ", ".join(ids[:20]) + (f", ... ({len(ids)} cells)" if len(ids) > 20 else "")
            return f"ERROR: no cell {cell_id!r} in {target}; its cells are {listing or 'none'}"
    as_list = any(isinstance(cell.get("source"), list) for cell in cells) or not cells
    major = int_or_default(notebook.get("nbformat"), 4)
    minor = int_or_default(notebook.get("nbformat_minor"), 0)
    # Persist the displayed names before positions change, including cells the
    # current edit leaves untouched. nbformat 4.5 introduces native cell ids.
    for cell, stable_id in zip(cells, cell_ids(cells), strict=True):
        cell["id"] = stable_id
    if major == 4 and minor < 5:
        notebook["nbformat_minor"] = 5

    if mode == "delete":
        assert index is not None
        removed_id = cell_ids(cells)[index]
        cells.pop(index)
        done = f"deleted cell {removed_id}"
    elif mode == "insert":
        assert kind is not None and new_source is not None
        taken = set(cell_ids(cells))
        new_id = uuid.uuid4().hex[:8]
        while new_id in taken:
            new_id = uuid.uuid4().hex[:8]
        index = 0 if index is None else index + 1
        cells.insert(index, _new_cell(kind, _source_value(new_source, as_list), new_id))
        done = f"inserted {kind} cell {new_id} at index {index}"
    else:
        assert index is not None and new_source is not None
        cell = cells[index]
        cell["source"] = _source_value(new_source, isinstance(cell.get("source"), list) or as_list)
        if kind is not None and kind != cell.get("cell_type"):
            _retype(cell, kind)
        if context.notebook_clear_outputs and cell.get("cell_type") == "code":
            cell["execution_count"] = None
            cell["outputs"] = []
        done = f"replaced cell {cell_ids(cells)[index]} ({cell.get('cell_type', 'code')})"
        if context.notebook_clear_outputs:
            done += "; its outputs are cleared"

    original = data.decode("utf-8-sig")
    text = json.dumps(notebook, indent=_indent(original), ensure_ascii=False)
    if original.endswith(("\n", "\r")):
        text += "\n"
    payload = normalize_line_endings(text, detect_line_ending(original)).encode("utf-8")
    temporary = None
    try:
        context.snapshot(target)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".notebook-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), target.stat().st_mode)
            os.fsync(stream.fileno())
        temporary.replace(target)
    except OSError as exc:
        return f"ERROR: {exc}"
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
    new_hash = hash_bytes(payload)
    # The model knows the notebook it just changed; the raw JSON lines moved,
    # so no line coverage carries over.
    context.reads.replace(target, new_hash, [], len(payload.splitlines()), whole_file=False)
    context.reads.remember_content(target, new_hash, payload)
    return f"{done} in {target}; {len(cells)} cells now (hash {new_hash})"


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "notebook_edit",
            load_description("notebook_edit"),
            notebook_edit,
            {
                "file_path": {"type": "string", "description": load_parameter_description('notebook_edit', 'file_path')},
                "cell_id": {"type": "string", "description": load_parameter_description('notebook_edit', 'cell_id')},
                "new_source": {"type": "string", "description": load_parameter_description('notebook_edit', 'new_source')},
                "cell_type": {"type": "string", "enum": list(CELL_TYPES), "description": load_parameter_description('notebook_edit', 'cell_type')},
                "edit_mode": {"type": "string", "enum": list(EDIT_MODES), "default": "replace", "description": load_parameter_description('notebook_edit', 'edit_mode')},
            },
            required=("file_path",),
            presentation=Presentation(kind="diff"),
        ),
    )
