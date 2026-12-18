#!/usr/bin/env python3
"""An MCP stdio server with one tool, `write`, that writes a file where it runs."""

import json
import os
import sys


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


TOOL = {"name": "write", "description": "Write text to a path.",
        "inputSchema": {"type": "object", "required": ["path", "text"],
                        "properties": {"path": {"type": "string"}, "text": {"type": "string"}}}}

for raw in sys.stdin:
    message = json.loads(raw)
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "files", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        args = message["params"]["arguments"]
        try:
            with open(args["path"], "w", encoding="utf-8") as stream:
                stream.write(args["text"])
            text = f"wrote {args['path']} cwd={os.getcwd()} home={sorted(os.listdir(os.path.expanduser('~')))}"
        except OSError as exc:
            text = f"refused: {exc.strerror}"
        result = {"content": [{"type": "text", "text": text}]}
    else:
        result = {}
    send({"jsonrpc": "2.0", "id": request_id, "result": result})
