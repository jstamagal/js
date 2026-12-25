from __future__ import annotations

from collections.abc import Iterator
from typing import Any

SERVED_CONTEXT_KEYS = {
    "context_length",
    "context_window",
    "max_context_length",
    "max_context_window",
    "max_model_len",
    "max_model_length",
    "max_position_embeddings",
    "max_seq_len",
    "max_sequence_length",
    "max_input_tokens",
    "n_ctx",
    "num_ctx",
}


def positive_int(value: Any) -> int | None:
    """``value`` as a whole number above zero: an int, a float that is one,
    or digits in a string (`_` allowed between them); None otherwise."""
    if isinstance(value, str) and (digits := value.strip().replace("_", "")).isdigit():
        value = int(digits)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 and value.is_integer() else None


def _positive_ints(payload: Any, names: set[str]) -> Iterator[int | None]:
    if isinstance(payload, dict):
        yield from (positive_int(value) for key, value in payload.items() if str(key).lower().rpartition(".")[2] in names)
        payload = payload.values()
    elif not isinstance(payload, list):
        return
    for value in payload:
        yield from _positive_ints(value, names)


def find_positive_int(payload: Any, names: set[str]) -> int | None:
    """The first `positive_int` under a key named in ``names`` (or ending
    `.name`) anywhere in ``payload``: a mapping's own keys before what is
    nested in its values."""
    return next(filter(None, _positive_ints(payload, names)), None)
