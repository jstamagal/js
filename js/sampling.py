"""Typed sampling settings and where each one goes in a request."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from . import messages as msgs


@dataclass(frozen=True)
class Sampling:
    """The sampling settings one model call sends. A field left None is not
    sent."""

    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    top_n_sigma: float | None = None
    xtc_probability: float | None = None
    xtc_threshold: float | None = None
    dry_multiplier: float | None = None
    dry_base: float | None = None
    dry_allowed_length: int | None = None
    dry_penalty_last_n: int | None = None
    dry_sequence_breakers: tuple[str, ...] | None = None
    repetition_penalty: float | None = None
    presence_penalty: float | None = None

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> Sampling:
        """The sampling settings among ``values``, a mapping of setting names
        to values `set` accepted. None leaves a field unset."""
        return cls(**{key: tuple(value) if isinstance(value, list) else value
                      for key in SAMPLING_FIELDS if (value := values.get(key.upper())) is not None})

    def as_dict_nonnull(self) -> dict[str, Any]:
        return {
            key: value
            for key in SAMPLING_FIELDS
            if (value := getattr(self, key)) is not None
        }

    def split(self, standard: frozenset[str]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The set fields as (the ``standard`` ones, every other one). The
        caller sends the first as the wire's own parameters and the second in
        ``extra_body``. Unset fields are in neither."""
        values = self.as_dict_nonnull()
        top = {key: value for key, value in values.items() if key in standard}
        extra = {key: (list(value) if isinstance(value, tuple) else value)
                 for key, value in values.items() if key not in standard}
        return top, extra


SAMPLING_FIELDS: tuple[str, ...] = tuple(field.name for field in fields(Sampling))


def split_entries(text: str, *, containers: str = "[]{}") -> list[str]:
    """``text`` cut at each ',' that is outside a JSON string and outside the
    JSON containers whose brackets ``containers`` lists."""
    entries = []
    start = depth = 0
    quoted = escaped = False
    for index, char in enumerate(text):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{" and char in containers:
            depth += 1
        elif char in "]}" and char in containers:
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            entries.append(text[start:index])
            start = index + 1
    entries.append(text[start:])
    return entries


def parse_template_kwargs(text: str) -> dict[str, Any]:
    """``key=value`` entries split by ',' (`TEMPLATE_KWARGS`, `--template-kwargs`)
    as the request's ``chat_template_kwargs``. A value is read as JSON
    (``false``, ``1``, ``"x"``); a value that is not JSON is that string.
    Raises ValueError naming the first entry that is not ``key=value`` or a
    key given twice."""
    out: dict[str, Any] = {}
    for entry in split_entries(text):
        key, sep, raw = entry.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep or not key or not raw:
            raise ValueError(msgs.EXPECTED_TEMPLATE_KWARGS.said(entry=entry.strip()))
        if key in out:
            raise ValueError(msgs.TEMPLATE_KWARGS_TWICE.said(key=key))
        try:
            out[key] = json.loads(raw)
        except ValueError:
            out[key] = raw
        try:
            json.dumps(out[key], allow_nan=False)
        except ValueError as exc:
            raise ValueError(msgs.SAMPLING_SAMPLING_MUST_BE_A_FINITE_NUMBER.words(
                key=f"template_kwargs.{key}",
            )) from exc
    return out
