"""The ACP library, imported without building its 240 message types: pydantic
builds each at its first use, and a session uses about thirty."""

from contextlib import suppress

import pydantic


def _import() -> None:
    config, pydantic.BaseModel.model_config = pydantic.BaseModel.model_config, pydantic.ConfigDict(defer_build=True)
    reads = None
    # Each type's source is parsed for the descriptions of its fields, which
    # only a JSON schema shows. Private: under another name the import works
    # and is slower.
    with suppress(ImportError, AttributeError):
        from pydantic._internal import _fields

        reads, _fields._update_fields_from_docstrings = _fields._update_fields_from_docstrings, lambda *_, **__: None
    try:
        import acp.stdio  # noqa: F401
    finally:
        pydantic.BaseModel.model_config = config
        if reads is not None:
            _fields._update_fields_from_docstrings = reads


_import()

from acp import RequestError, schema  # noqa: E402
from acp.agent.router import build_agent_router  # noqa: E402
from acp.connection import Connection  # noqa: E402
from acp.stdio import stdio_streams  # noqa: E402

__all__ = ["Connection", "RequestError", "build_agent_router", "schema", "stdio_streams"]
