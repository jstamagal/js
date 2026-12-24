"""Notebook output summaries size each MIME payload as it is stored."""

import base64
import re

import pytest

from js.toolkit import notebook


@pytest.mark.parametrize("mime, payload, size", [
    ("text/latex", "$$x^2$$" * 400, 2800),
    ("text/markdown", ["é", "文"], 5),
    ("application/javascript", "alert(1)", 8),
    ("image/svg+xml", "<svg>é</svg>", 13),
    ("application/json", {"é": [True, None]}, 20),
    ("image/png", base64.b64encode(b"ab").decode(), 2),
    ("application/pdf", base64.b64encode(b"abcde").decode(), 5),
])
def test_output_summary_sizes_by_mime(mime, payload, size):
    [heading] = notebook.summarize_output({"output_type": "display_data", "data": {mime: payload}}, 10)
    number, unit = re.search(r"([\d.]+)\s*(\w)", heading.partition(mime)[2]).groups()
    # Bytes are exact; a size in kilobytes is as near as its rounding.
    shown = float(number) * (1024 if unit in "kK" else 1)
    assert shown == (pytest.approx(size, rel=0.1) if unit in "kK" else size)
