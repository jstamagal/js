"""For install hooks: python -m js.mcp_install NAME JSON; a name already set is left alone."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import mcp_config, paths, settings as _s, settings_file


def add_server(path: Path, name: str, server: dict) -> bool:
    spec = _s.SPEC_BY_KEY["MCP_SERVERS"]
    current = settings_file.read(path).settings.get(spec.key) or {}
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
        add_server(path, name, server)
    except (ValueError, mcp_config.MCPConfigError, settings_file.SettingsFileError) as exc:
        print(f"!! MCP server {name}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
