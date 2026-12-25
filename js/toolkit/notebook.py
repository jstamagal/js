"""Jupyter notebooks: `read` without an offset or limit shows an .ipynb as
cells, and with one as the JSON it is, which `edit` changes.

A cell's id is its nbformat `id`; a notebook older than nbformat 4.5 has none,
and its cells are named `cell-N` by 0-based index.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import Any

from . import pi_text

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Characters of one output's text shown per shown line.
_CHARS_PER_LINE = 200
_BETWEEN_CELLS = re.compile(r"[\s,]*")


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


def _parts(notebook: dict, shown: str, max_lines: int) -> list[str]:
    """What a read shows of the notebook: a heading, then each cell."""
    cells = notebook["cells"]
    language = _language(notebook)
    version = f"nbformat {notebook.get('nbformat', '?')}.{notebook.get('nbformat_minor', '?')}"
    about = ", ".join(part for part in (language, version) if part)
    count = f"{len(cells)} cell" + ("" if len(cells) == 1 else "s")
    parts = [f"{shown}: notebook, {count} ({about})"]
    for index, (cell, cell_id) in enumerate(zip(cells, cell_ids(cells))):
        kind = str(cell.get("cell_type", "code"))
        head = f"[cell {index} id={cell_id} {kind}"
        if kind == "code":
            count_value = cell.get("execution_count")
            head += f" [{count_value if count_value is not None else ' '}]"
        out = ["\n", head + "]", _text(cell.get("source")) or "(empty)"]
        outputs = cell.get("outputs") if isinstance(cell.get("outputs"), list) else []
        if outputs:
            out.append(f"[outputs of {cell_id}]")
            for output in outputs:
                if isinstance(output, dict):
                    out.extend(f"  {line}" for line in summarize_output(output, max_lines))
        parts.append("\n".join(out))
    return parts


@dataclass(frozen=True)
class Cells:
    """The notebook ``data`` as a read shows it: ``parts``, its heading and
    its cells, or the first ``kept`` of them and which line of the file the
    next cell starts at."""

    data: bytes
    shown: str
    parts: list[str]
    kept: int | None = None
    next_line: int = 0

    def within(self, most: int) -> Cells | pi_text.Page:
        """The cells that fit in ``most`` bytes. When not one does, or none
        starts on a line of its own, a page of the file's JSON."""
        sizes = list(accumulate(len(part.encode()) for part in self.parts[:self.kept]))
        if sizes[-1] <= most - (0 if self.kept is None else pi_text.NOTICE_BYTES):
            return self
        kept = bisect_right(sizes, most - pi_text.NOTICE_BYTES)
        starts = _cell_lines(self.data.decode("utf-8-sig")) if kept > 1 else []
        while kept > 1 and starts and starts[kept - 1] == starts[kept - 2]:
            kept -= 1
        if kept < 2 or not starts:
            return pi_text.read(self.data, None, None, self.shown, max(0, most - pi_text.NOTICE_BYTES))
        return replace(self, kept=kept, next_line=starts[kept - 1])

    def each(self, change: Callable[[str], str]) -> Cells:
        return replace(self, shown=change(self.shown), parts=[change(part) for part in self.parts])

    def __str__(self) -> str:
        text = "".join(self.parts[:self.kept])
        if self.kept is None:
            return text
        total = self.data.count(b"\n") + 1
        return f"{text}\n\n[Showing lines 1-{self.next_line - 1} of {total}. Use offset={self.next_line} to continue.]"


def _cell_lines(text: str) -> list[int]:
    """The line of the notebook's JSON ``text`` each cell starts at; empty
    when they are not where they are looked for."""
    found = re.search(r'"cells"\s*:\s*\[\s*', text)
    cells: list[Any] = json.loads(text)["cells"]
    lines: list[int] = []
    if found is None:
        return lines
    decoder, at, line, counted = json.JSONDecoder(), found.end(), 1, 0
    for cell in cells:
        line, counted = line + text.count("\n", counted, at), at
        lines.append(line)
        try:
            there, at = decoder.raw_decode(text, at)
        except ValueError:
            return []
        if there != cell:
            return []
        at = _BETWEEN_CELLS.match(text, at).end()  # type: ignore[union-attr]
    return lines


def cells(data: bytes, shown: str, max_lines: int) -> Cells | None:
    """The notebook ``data`` as cells, with ``max_lines`` lines of each
    output; None when it is no notebook."""
    notebook = _load(data)
    return None if notebook is None else Cells(data, shown, _parts(notebook, shown, max(0, max_lines)))
