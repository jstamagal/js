"""Stopping a stdio server stops the processes it started."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import textwrap
import time

import pytest

from js.mcp.client import MCPClient, MCPClientError
from js.mcp.transports import StdioTransport

SERVER = textwrap.dedent("""
    import json, signal, subprocess, sys, time
    end, pids = sys.argv[1:]
    if end == "stays":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # js reads a dead server's stdout until the last process that holds it ends.
    out = subprocess.DEVNULL if end == "crashes" else None
    helpers = [
        subprocess.Popen(["sleep", "60"], stdout=out),
        subprocess.Popen(["sleep", "60"], stdout=out, process_group=0),
        subprocess.Popen(["sleep", "60"], stdout=out, start_new_session=True),
    ]
    with open(pids, "w") as f:
        f.write(" ".join(str(helper.pid) for helper in helpers))
    for line in sys.stdin:
        message = json.loads(line)
        if message["method"] == "initialize":
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "helpers", "version": "1"}}}), flush=True)
        if message["method"] == "tools/call":
            sys.exit(3)
    while end == "stays":
        time.sleep(1)
""")


def running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="a session's processes are read from /proc")
@pytest.mark.parametrize("end", ["exits", "stays", "crashes"])
def test_a_stopped_server_leaves_none_of_its_session_behind(end, tmp_path, caplog):
    script, pids = tmp_path / "server.py", tmp_path / "pids"
    script.write_text(SERVER)

    async def drive():
        client = MCPClient(
            lambda: StdioTransport(sys.executable, (str(script), end, str(pids)), terminate_timeout=0.2, close_timeout=0.2),
            reconnect_attempts=0,
        )
        await client.initialize(timeout=5)
        if end == "crashes":
            with pytest.raises(MCPClientError, match="exited with status 3"):
                await client.call_tool("any", {}, timeout=5)
        await client.close()

    asyncio.run(drive())
    child, own_group, own_session = map(int, pids.read_text().split())
    try:
        deadline = time.monotonic() + 2
        while (running(child) or running(own_group)) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not running(child) and not running(own_group)
        # One that made a session of its own meant to stay, as after a shell command.
        assert running(own_session)
    finally:
        os.kill(own_session, signal.SIGKILL)
    assert not caplog.records    # js would print what asyncio warns of
