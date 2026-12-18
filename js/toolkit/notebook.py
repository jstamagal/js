"""Jupyter notebooks: `read` shows an .ipynb as cells.

A cell's id is its nbformat `id`; a notebook older than nbformat 4.5 has none,
and its cells are named `cell-N` by 0-based index. The notebook view records a
read of the file (path and content hash) but no line coverage: `patch` on the
raw JSON still needs a ranged `read` of the lines it edits.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from pathlib import Path
from typing import Any

from .core import ToolContext
from .file_bytes import hash_bytes, read_regular_bytes
from .sanitize import int_or_default

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Characters of one output's text shown per shown line.
_CHARS_PER_LINE = 200


class NotebookError(Exception):
    """The file is not a notebook js can show. The message is one line."""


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
