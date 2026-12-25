# Installing and running js; working on js itself

## What `js` on PATH is

`~/.local/bin/js` is a small sh launcher marked `# js launcher written by just
install`. It execs `<release>/.venv/bin/js`, where `<release>` is
`~/.local/share/js/current` (`JS_RELEASE_ROOT`), a link to
`releases/<commit>`: a frozen copy of the checkout (`git archive`) with its own
venv. So editing `~/js` changes nothing on PATH until the next `just install`.

## `just install`

`just install [--full] [--update] [--no-sudo] [--yes]` runs `install.sh`, which
is also the curl one-liner for a bare box. In order: git, cc, ar, bash, tar,
kernel headers and working https from the package manager when missing (sudo,
after a one-second `^C` window; `--no-sudo` never), else rootless (git through
pixi, `cc` as Zig's clang through `uv tool`); eget (a static build when the
release cannot run on this libc); the checkout (cloned when piped); every tool
in `defaults/etc/tools/base` (+`full`) through eget into `~/js/tools/bin`, go and
node through `eget sdk`; rustup; `~/js/tools/env.sh` and one line sourcing it
at the top of `~/.bashrc`, `~/.zshrc`, `~/.profile`; then `just release`; then
each tool's install hook (`defaults/etc/tools/*/NAME.sh`). What is there stays
and is not asked about: a rerun with nothing new, or after a pull that changed
only Python, needs no network and no compiler. `--update` is what looks for
newer tools.

`just release`: refuse a linked worktree; build `releases/<commit>` once
(`uv sync --no-dev --inexact` on uv's own Python with the platform's extras,
`kernel vision browser`, musl drops browser; `tools/bin` linked to the
checkout's; the Rust parts in it, under names ending in a hash of their sources
so that releases each find their own, and compiled only when neither it nor
`~/.cache/js/rust` has them; Chromium, optional); write the launcher; link
`jswarm`; check `command -v js` is the launcher; then
`python -m js.install` asks (TTY only) for missing `TYPESAFE_API_KEY`,
`SERPER_API_KEY`, `CONTEXT7_API_KEY` (saved to
`<home>/etc/auth/.env`, mode 600) and, when the default `MODEL` does not route,
offers to add a provider through the login flow. With `JS_INSTALL_YES`
(`install.sh --yes`) it asks nothing and saves the keys set in the
environment. The old release stays current until the new one is whole; an
install that stops before that says which js runs and how to go on.
`just uninstall` removes the launcher, any uv-tool js and the jswarm link.

## Running js from a checkout

| Command | Use |
|---|---|
| `just run …` | `uv run <extras> js "$@"`; syncs the venv to `uv.lock` first. No args = REPL. `just run -p "task"` passes through unchanged. |
| `uv run js …` | Same, without the justfile's `.env` load. |
| `~/js/.venv/bin/js` | **Don't call it directly.** Code changes are live (editable), but nothing syncs the venv to `uv.lock`: after a pull that adds or bumps a dependency it runs a stale env. |
| `python -m js` | Same entry as `js` (`js.entry:main`). |
| `just sync` | Rebuild the env from `uv.lock` (+ test extra, Chromium, binaries, the Rust parts). The fix for a broken env. Does not touch the launcher, keys or rc files. |
| `just shell` | bash with the project env active. |
| `just commit` | `js --commit` with **no arguments** (just reads extra words as recipe names). |

Package changes go through uv (`uv add`, `just lock`, `just upgrade`);
`uv.lock` is the truth. A `pip install` into `.venv` survives
`just sync` (it runs `uv sync --inexact`) but is not in the lock, so no other
checkout or box gets it.

## Changing js

1. Run this checkout's code with `just run …` (its own `.venv`).
2. Test against a throwaway home so `~/.js` is untouched:
   `just run --home /tmp/jsh -p "…"` or `JS_HOME=/tmp/jsh just run …`.
   Every start writes the home skeleton into the selected home.
   A model-free endpoint for checks: any OpenAI chat-completions SSE server,
   reached with `-u openai+http://fake@127.0.0.1:PORT/v1` (no key needed).
3. `just lint` (ruff) before calling it clean; `just test` (the tests your change touches).

Note: `-C` into a worktree under `~/.js` is refused by the stock
`JAIL_HIDE` (`~/.js` is hidden). Jail a js run elsewhere, or override
`JAIL_HIDE` for that run.

## Recipes worth knowing

`just --list` shows them all. The daily ones: `run`, `sync`, `lint`,
`check` (lint + dependency freshness), `test` (the tests your change touches, or the
ones you name), `test-all` (the whole offline suite, once before landing; cached
per tree state, `--force` reruns), `test-file FILE`,
`test-live` (needs provider creds), focused suites `test-cli`,
`test-runtime`, `test-tools`, `test-subagents`,
`test-memory`, `test-vision`; `install`, `uninstall`, `upgrade`, `lock`,
`deps-outdated`, `tools`, `tools-update` (`install.sh --update`),
`tools-outdated`, `install-browser`; benches `swarmbench`, `toolbench*`.
