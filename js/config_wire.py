"""What a run was started with (`cli_options.RunOptions`,
`config.InvocationSources`, live settings) as JSON and back, for a child js
that repeats it (`js bench` in a window).

JSON has no tuple, and those hold some, so `encode_value` tags them and
`decode_value` takes the tag back off: a tagged value is an object whose one
key is the tag. A value of a type JSON cannot carry is refused at
`encode_value`, naming where it sits."""

from __future__ import annotations

from typing import Any

_TUPLE = "$tuple"


def encode_value(value: Any, where: str = "value") -> Any:
    """``value`` as JSON-able data with its tuples tagged. ``where`` names it
    in the TypeError for a type JSON cannot carry."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (tuple, list)):
        items = [encode_value(item, f"{where}[{index}]") for index, item in enumerate(value)]
        return {_TUPLE: items} if isinstance(value, tuple) else items
    if isinstance(value, dict) and all(isinstance(key, str) for key in value) and list(value) != [_TUPLE]:
        return {key: encode_value(item, f"{where}.{key}") for key, item in value.items()}
    raise TypeError(f"{where}: a {type(value).__name__} cannot cross to a child process")


def decode_value(data: Any) -> Any:
    """The value `encode_value` made ``data`` from."""
    if isinstance(data, list):
        return [decode_value(item) for item in data]
    if not isinstance(data, dict):
        return data
    if list(data) == [_TUPLE]:
        return tuple(decode_value(item) for item in data[_TUPLE])
    return {key: decode_value(item) for key, item in data.items()}
