"""What a task result says, for tests that check a worker's answer."""

from __future__ import annotations

import re


def without_digest(result: str) -> str:
    """``result`` without the digest of the worker's board (`js.board.digest`), the
    paragraph that ends it and opens with the worker's handle."""
    return re.sub(r"\n\n[a-z]+\d+(\.\d+)*\b[^\n]*(\n[\s\S]*)?$", "", result)
