"""The real data the cases are fired with, written once per run into the
run's work directory. Everything is deterministic: the same bytes every run
and every commit.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

SIZES = {"1k": 1_000, "100k": 100_000, "1m": 1_000_000, "10m": 10_000_000, "30m": 30_000_000}


def code_line(n: int) -> str:
    """Line ``n`` (1-based) of the text files: code-like, with its number in
    it, so a case can check that exactly that line came back."""
    return f"def handler_{n}(value):  # jsmark line {n} of the data files, some text after it\n"


def text_of(size: int) -> bytes:
    out, n, total = [], 1, 0
    while total < size:
        line = code_line(n).encode()
        out.append(line)
        total += len(line)
        n += 1
    return b"".join(out)[:size]


def line_count(size: int) -> int:
    return text_of(size).count(b"\n")


def png(width: int = 64, height: int = 48) -> bytes:
    """A small RGB PNG, written by hand."""
    rows = b"".join(b"\x00" + b"".join(bytes((x * 4 % 256, y * 5 % 256, (x + y) % 256)) for x in range(width))
                    for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def pdf(lines: int = 40) -> bytes:
    """A one-page text PDF with ``lines`` lines, ``jsmark pdf line N``."""
    text = "BT /F1 11 Tf 40 760 Td 13 TL " + " ".join(f"(jsmark pdf line {n}) Tj T*" for n in range(1, lines + 1)) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for index, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def notebook(cells: int = 12) -> str:
    out = []
    for n in range(cells):
        if n % 3 == 2:
            out.append({"cell_type": "markdown", "id": f"m{n}", "metadata": {}, "source": f"# jsmark heading {n}\n"})
        else:
            out.append({"cell_type": "code", "id": f"c{n}", "metadata": {}, "execution_count": n,
                        "source": f"x_{n} = {n}\nprint('jsmark cell {n}', x_{n})\n",
                        "outputs": [{"output_type": "stream", "name": "stdout", "text": f"jsmark cell {n} {n}\n"}]})
    return json.dumps({"cells": out, "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3",
                                                                 "language": "python"}},
                       "nbformat": 4, "nbformat_minor": 5}, indent=1)


def tree(root: Path, files: int = 2000) -> None:
    """A source tree to search: python, markdown and go files in nested
    directories, every 100th file holding the word ``needle_marker``."""
    for n in range(files):
        directory = root / f"pkg{n % 20}" / f"sub{n % 7}"
        directory.mkdir(parents=True, exist_ok=True)
        suffix = (".py", ".md", ".go", ".txt")[n % 4]
        body = "".join(code_line(n * 10 + k) for k in range(30))
        if n % 100 == 0:
            body += f"needle_marker found in file {n}\nNEEDLE_MARKER in capitals\n"
        (directory / f"file{n}{suffix}").write_text(body, encoding="utf-8")


def workspace(ws: Path) -> Path:
    """Write the workspace once; a ``.done`` marker skips it on a later run
    in the same work directory."""
    done = ws / ".done-2"
    if done.exists():
        return ws
    ws.mkdir(parents=True, exist_ok=True)
    for name, size in SIZES.items():
        (ws / f"text-{name}.txt").write_bytes(text_of(size))
    (ws / "long-lines.txt").write_text("".join(f"{n}: " + ("wide " * 4000) + "\n" for n in range(1, 11)))
    (ws / "one-line.txt").write_text("jsmark no line break " * 100_000)
    (ws / "doc.pdf").write_bytes(pdf())
    (ws / "image.png").write_bytes(png())
    (ws / "book.ipynb").write_text(notebook())
    (ws / "data.bin").write_bytes(bytes(range(256)) * 256)
    (ws / "pages.md").write_text("# jsmark page\n\n" + "".join(f"Paragraph {n} of the markdown.\n\n" for n in range(50)))
    (ws / "page.html").write_text("<html><body><h1>jsmark html</h1>" + "".join(f"<p>para {n}</p>" for n in range(50))
                                  + "<button id='go' onclick=\"document.body.dataset.done='yes'\">go</button></body></html>")
    (ws / "mod.py").write_text("".join(code_line(n) + "    return value\n" for n in range(1, 200)))
    (ws / "pyproject.toml").write_text("[project]\nname = 'jsmark-data'\n")
    tree(ws / "tree")
    done.write_text("")
    return ws
