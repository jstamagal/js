# The tools install.sh puts in ~/js/tools/bin

`base/` is what `just install` (or `install.sh`) installs: the tools js itself
runs on, plus go, node and nvim. `full/` is what `just install --full` adds: the
things agents reach for on a fresh box. Once a box has had `--full`, later
installs and `--update` keep it full.

## Add a tool

Drop one file in `base/` or `full/`, named after the program it gives you:

    # full/gh.toml
    [packages.gh]
      repo = "cli/cli"
      asset_filters = ["SUF:.tar.gz"]
      file = "gh"

The file is an [eget](https://github.com/inherelab/eget) package section
(`docs/config.md` there lists every field). eget picks the asset for this OS and
CPU by itself; `asset_filters` narrows what is left (`musl`, `SUF:.tar.gz`,
`^android` to exclude), `file` names what to take out of an archive, `name`
renames a bare binary. Everything lands in `~/js/tools/bin`, always the latest
release; `install.sh --update` moves each one to its newest.

To try a filter: `eget query -a assets OWNER/REPO` lists the assets.

## Per-platform lines

A line starting `#@TAG ` is used only where TAG matches: `gnu` or `musl` (the
libc), `amd64` or `arm64`:

    #@gnu  asset_filters = ["linux-gnu", "SUF:.zip"]
    #@musl  asset_filters = ["linux-musl", "SUF:.zip"]

`@LIBC@` (gnu/musl), `@ARCH@` (amd64/arm64), `@TOOLS@` (~/js/tools) and
`@BIN@` are replaced everywhere in the file.

## Directives

    #js: needs gnu musl/amd64        install only on these (libc, arch or libc/arch)
    #js: link share/nvim/bin/nvim    link these (paths under ~/js/tools) into bin
    #js: sdk go go go gofmt          eget sdk install go@latest; link go and gofmt
                                     from the newest share/sdk/go/<version>/bin
    #js: pkg neovim                  where `needs` rules the release out: the
                                     distro package instead, when the package
                                     manager may be used (not under --no-sudo)

`sdk` takes the SDK's name, its directory under `share/sdk` (the `target` of its
`[sdk.NAME]` section), then the programs to link.

## Install hooks

`NAME.sh` runs after js is installed, under `sh`, with these set:

    JS_DIR TOOLS BIN   the checkout, ~/js/tools, ~/js/tools/bin
    JS_HOME            ~/.js
    JS_PY              the Python of the installed js
    TOOL_DIR           NAME/ beside the hook, for files it ships (a skill, a config)
    LIBC ARCH          gnu|musl, amd64|arm64
    UPDATE             1 under --update, else 0: what is there is left alone

A hook can stand alone (`full/hf.sh` installs the Hugging Face CLI with `uv
tool`), or follow its `NAME.toml` (`full/sculta.sh` registers the MCP server
Sculta brought and copies its skill from `full/sculta/skill/`). Add an MCP
server with:

    "$JS_PY" -m js.mcp_install NAME '{"command": "...", "load": "lazy"}'

which leaves a server the operator already has alone. Hooks must be safe to
rerun: every install runs them again.

## Your own

`~/.js/etc/tools/base/` and `~/.js/etc/tools/full/` take the same files. One
there replaces the stock file of the same name; an empty `NAME.off` drops the
stock tool.
