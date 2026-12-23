"""A `Config` as JSON and back, for a child process that runs on its parent's
config (a subagent's worker): ``decode(json.loads(json.dumps(encode(cfg))))``
equals ``cfg`` field by field, the ``compare=False`` fields included.

JSON has no Path, tuple, int-keyed dict or read-only mapping, and a Config
holds all four, so `encode_value` tags them and `decode_value` takes the tags
back off: a tagged value is an object with exactly one key, the tag. A plain
dict whose only key happens to be a tag goes as a ``$dict`` too. ``mcp``, the
resolved MCP servers, goes whole rather than resolved again in the child: a
run may have dropped them (an exact tool surface) or added a client's
(`prompt_run`), neither of which its settings say. A value of any other type
is refused at `encode`, naming where it sits."""

from __future__ import annotations

import dataclasses
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Any

from . import config, mcp_config, routing

_PATH, _TUPLE, _DICT, _MAPPING = "$path", "$tuple", "$dict", "$mapping"
_MCP, _MCP_SERVER, _ASK = "$mcp", "$mcp_server", "$ask"
_DATACLASSES = {_MCP: mcp_config.MCPConfiguration, _MCP_SERVER: mcp_config.MCPServer, _ASK: routing.Ask}
_TAG_OF = {kind: tag for tag, kind in _DATACLASSES.items()}
_TAGS = frozenset({_PATH, _TUPLE, _DICT, _MAPPING, *_DATACLASSES})


def encode(cfg: config.Config) -> dict[str, Any]:
    """``cfg``'s fields as a JSON-able object, for `decode`."""
    if type(cfg) is not config.Config:
        raise TypeError(f"config_wire encodes a js.config.Config, not {type(cfg).__name__}")
    return {item.name: encode_value(getattr(cfg, item.name), item.name) for item in dataclasses.fields(cfg)}


def decode(data: dict[str, Any]) -> config.Config:
    """The Config `encode` made ``data`` from."""
    return config.Config(**{name: decode_value(value) for name, value in data.items()})


def encode_value(value: Any, where: str = "value") -> Any:
    """``value`` as JSON-able data with its Paths, tuples, int-keyed dicts,
    read-only mappings and MCP definitions tagged. ``where`` names it in the
    TypeError for a type JSON cannot carry."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, PurePath):
        return {_PATH: str(value)}
    if isinstance(value, tuple):
        return {_TUPLE: [encode_value(item, f"{where}[{index}]") for index, item in enumerate(value)]}
    if isinstance(value, list):
        return [encode_value(item, f"{where}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, MappingProxyType):
        return {_MAPPING: encode_value(dict(value), where)}
    if isinstance(value, dict):
        if all(isinstance(key, str) for key in value) and not (len(value) == 1 and next(iter(value)) in _TAGS):
            return {key: encode_value(item, f"{where}.{key}") for key, item in value.items()}
        return {_DICT: [[encode_value(key, f"{where} key"), encode_value(item, f"{where}[{key!r}]")]
                        for key, item in value.items()]}
    tag = _TAG_OF.get(type(value))
    if tag is not None:
        return {tag: {item.name: encode_value(getattr(value, item.name), f"{where}.{item.name}")
                      for item in dataclasses.fields(value)}}
    raise TypeError(f"{where}: a {type(value).__name__} cannot cross to a child process")


def decode_value(data: Any) -> Any:
    """The value `encode_value` made ``data`` from."""
    if isinstance(data, list):
        return [decode_value(item) for item in data]
    if not isinstance(data, dict):
        return data
    if len(data) == 1:
        tag, inner = next(iter(data.items()))
        if tag == _PATH:
            return Path(inner)
        if tag == _TUPLE:
            return tuple(decode_value(item) for item in inner)
        if tag == _DICT:
            return {decode_value(key): decode_value(item) for key, item in inner}
        if tag == _MAPPING:
            return MappingProxyType(decode_value(inner))
        if tag in _DATACLASSES:
            return _DATACLASSES[tag](**{name: decode_value(item) for name, item in inner.items()})
    return {key: decode_value(item) for key, item in data.items()}
