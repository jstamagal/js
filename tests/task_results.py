"""What a task result says, for tests that check a worker's answer."""

from __future__ import annotations

import re


def without_digest(result: str) -> str:
    """``result`` without the digest of the worker's board that ends it (`js.board.digest`)."""
    return re.sub(r"\n\n\S+'s board: ran on [^\n]*(\n[\s\S]*)?$", "", result)
