"""Add an MCP server to the home settings file, for install hooks.

    python -m js.mcp_install NAME '{"command": "/path/to/server", "load": "lazy"}'

A tool's install hook (defaults/tools/*/NAME.sh, run by install.sh) uses this
to register the server it brought. A server already set under that name is
left as it is, so a rerun or the operator's own entry is never overwritten.
The entry is checked the way a start checks MCP_SERVERS before it is written.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import mcp_config, paths, settings as _s, settings_file


def add_server(path: Path, name: str, server: dict) -> bool:
    """Add ``server`` as MCP_SERVERS[``name``] in the settings file at
    ``path``. Whether it was added: False when ``name`` is already there."""
    spec = _s.SPEC_BY_KEY["MCP_SERVERS"]
    current = _s.get_dotted(settings_file.read(path).settings, spec.path, None) or {}
    if name in current:
        return False
    servers = {**current, name: server}
    mcp_config.parse_servers(servers)
    settings_file.update(path, {"MCP_SERVERS": servers})
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m js.mcp_install NAME JSON", file=sys.stderr)
        return 2
    name, text = args
    try:
        server = json.loads(text)
        if not isinstance(server, dict):
            raise ValueError("the server must be a JSON object")
        path = paths.global_settings_file()
        added = add_server(path, name, server)
    except (ValueError, mcp_config.MCPConfigError, settings_file.SettingsFileError) as exc:
        print(f"!! MCP server {name}: {exc}", file=sys.stderr)
        return 1
    print(f"MCP server {name}: {'added to' if added else 'already in'} {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
