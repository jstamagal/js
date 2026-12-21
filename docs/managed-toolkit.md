# Managed toolkit

js's command-line tools live in the checkout's `tools/bin`. `install.sh`
installs the latest release of each through eget: rg, fd, bat, fzf, ast-grep,
aria2c, obscura (with the obscura-worker it spawns), uv, just and nvim; go and
node come from `eget sdk`. eget's config is `~/js/tools/eget/eget.toml`, which
install.sh writes. `install.sh --update` refreshes them all to their latest
releases.

`resolve_binary` in `js/tool_binaries.py` finds a tool: `tools/bin/<name>`
first, then PATH while `TOOL_BINARY_PATH_FALLBACK` is on (the default). `shell`
puts `tools/bin` first on PATH (`SHELL_MANAGED_PATH`), so a command reaches the
tools by name.

`fetch` downloads through `tools/bin/aria2c` (`download_with_aria2`): a
segmented, resumable transfer into a hidden partial that is published
atomically on success. Without aria2c it falls back to urllib and says so once
per process.
