"""Imports the ACP library with pydantic's defer_build, so a message type is built at first use."""

from contextlib import suppress

import pydantic


def _import() -> None:
    config, pydantic.BaseModel.model_config = pydantic.BaseModel.model_config, pydantic.ConfigDict(defer_build=True)
    reads = None
    # Private pydantic function, skipped to save import time; if it is renamed, import is slower.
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
