"""Jupyter notebooks: `read` without an offset or limit shows an .ipynb as
cells. With one it shows the JSON the file holds, which `edit` changes. The
cells are the lines after the JSON's last, so a page of them can be read on
from any line, also when the JSON is all on one.

A cell's id is its nbformat `id`; a notebook older than nbformat 4.5 has none,
and its cells are named `cell-N` by 0-based index.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Characters of one output's text shown per shown line.
_CHARS_PER_LINE = 200
# A line of more characters is numbered as several, so that a page made small by
# many reads at once has room for one; `joined` makes them one line again. The
# mark that ends each but the last is a character no text has.
_PART = 250
_PART_END = "\ufdd0"


def _load(data: bytes) -> dict | None:
    """The notebook ``data`` holds, None when it is not one js can show."""
    try:
        notebook = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    return notebook if isinstance(cells, list) and all(isinstance(cell, dict) for cell in cells) else None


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


def joined(page: str) -> str:
    """A page of `cells` as the model reads it."""
    return page.replace(f"{_PART_END}\n", "").replace(_PART_END, " [...]")


def _clip(text: str, max_lines: int) -> list[str]:
    lines = _ANSI.sub("", text).rstrip("\n").splitlines()
    shown = [line if len(line) <= _CHARS_PER_LINE else line[:_CHARS_PER_LINE] + " [...]" for line in lines[:max_lines]]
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


def cells(data: bytes, shown: str, max_lines: int, after: int) -> str | None:
    """The notebook ``data``, whose JSON has ``after`` lines, as cells with at
    most ``max_lines`` lines of each output; None when it is no notebook."""
    notebook = _load(data)
    if notebook is None:
        return None
    cells = notebook["cells"]
    language = _language(notebook)
    version = f"nbformat {notebook.get('nbformat', '?')}.{notebook.get('nbformat_minor', '?')}"
    about = ", ".join(part for part in (language, version) if part)
    count = f"{len(cells)} cell" + ("" if len(cells) == 1 else "s")
    out = [f"{shown}: notebook, {count} ({about}); lines 1-{after} are its JSON"]
    for index, (cell, cell_id) in enumerate(zip(cells, cell_ids(cells))):
        kind = str(cell.get("cell_type", "code"))
        head = f"[cell {index} id={cell_id} {kind}"
        if kind == "code":
            count_value = cell.get("execution_count")
            head += f" [{count_value if count_value is not None else ' '}]"
        out += ["", head + "]", _text(cell.get("source")) or "(empty)"]
        outputs = cell.get("outputs") if isinstance(cell.get("outputs"), list) else []
        if outputs:
            out.append(f"[outputs of {cell_id}]")
            for output in outputs:
                if isinstance(output, dict):
                    out.extend(f"  {line}" for line in summarize_output(output, max(0, max_lines)))
    # A NUL would make it a binary file.
    return "\n".join(line if len(line) <= _PART else f"{_PART_END}\n".join(
        line[at:at + _PART] for at in range(0, len(line), _PART))
        for line in "\n".join(out).replace("\0", "\ufffd").split("\n"))
