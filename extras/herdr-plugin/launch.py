"""Herdr plugin action: open js in a new pane beside the focused one.

`new` starts a fresh chat, `pick` opens js's chat picker (`js --session`).
The new pane takes the focused pane's directory and splits to the right when
the pane is wide, down when it is tall. The command is `js`, or the first line
of `command` in the plugin's config directory (`herdr plugin config-dir
js.launcher`), e.g. `js --agent coder`.
"""

import json
import os
import shlex
import subprocess
import sys

HERDR = os.environ.get("HERDR_BIN_PATH") or "herdr"


def herdr(*args: str) -> dict:
    done = subprocess.run([HERDR, *args], capture_output=True, text=True, timeout=15)
    if done.returncode != 0:
        sys.exit(f"herdr {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return json.loads(done.stdout or "{}").get("result", {})


def js_command(mode: str) -> list[str]:
    command = ["js"]
    config = os.path.join(os.environ.get("HERDR_PLUGIN_CONFIG_DIR", ""), "command")
    if os.path.isfile(config):
        with open(config, encoding="utf-8") as handle:
            line = handle.readline().strip()
        if line:
            command = shlex.split(line)
    return [*command, "--session"] if mode == "pick" else command


def direction(pane: str) -> str:
    """right for a wide pane, down for a tall one (a cell is about twice as tall as wide)."""
    try:
        layout = herdr("pane", "layout", "--pane", pane)
    except SystemExit:
        return "right"
    for node in (layout.get("layout") or {}).get("panes") or []:
        if node.get("pane_id") == pane:
            rect = node.get("rect") or {}
            return "right" if rect.get("width", 0) >= 2 * rect.get("height", 0) else "down"
    return "right"


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "new"
    context = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    pane = context.get("focused_pane_id") or os.environ.get("HERDR_PANE_ID")
    cwd = context.get("focused_pane_cwd") or context.get("workspace_cwd") or os.path.expanduser("~")
    if not pane:
        sys.exit("no focused pane to open js beside")
    split = herdr("pane", "split", pane, "--direction", direction(pane), "--cwd", cwd, "--focus")
    new_pane = split["pane"]["pane_id"]
    herdr("pane", "run", new_pane, shlex.join(js_command(mode)))
    print(new_pane)


if __name__ == "__main__":
    main()
