# Managed toolkit

js's command-line tools live in the checkout's `tools/bin`. `install.sh`
(`just install`) installs the latest release of each through eget, from the
list in `defaults/etc/tools/base` (and `full`, with `--full`), one file per tool;
`defaults/etc/tools/README.md` is how to add one. eget's config,
`~/js/tools/eget/eget.toml`, is written from that list on every run.
`just install --update` (or `just tools-update`) moves them all to their latest
releases; `just tools-outdated` lists what trails. A release `tools/bin` is a
link to the checkout's, so every release sees the same tools.

`resolve_binary` in `js/tool_binaries.py` finds a tool: `tools/bin/<name>`
first, then PATH while `TOOL_BINARY_PATH_FALLBACK` is on (the default). `shell`
puts `tools/bin` first on PATH (`SHELL_MANAGED_PATH`), so a command reaches the
tools by name.

`fetch` hands a GET answered with 2 MiB or more to `tools/bin/aria2c`
(`download_with_aria2`): a segmented, resumable transfer into a hidden partial
that is published atomically on success. Without aria2c it falls back to urllib and says so once
per process. Under `-C` a `save=` goes through urllib.
