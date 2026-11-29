# Installing and running js; working on js itself

## What `js` on PATH is

`just install` (run in the main checkout, `~/js`) writes `~/.local/bin/js`,
a small sh launcher marked `# js launcher written by just install`:

```sh
uv sync --quiet --no-dev --inexact --project ~/js <extras>   # warns and goes on if it fails
exec ~/js/.venv/bin/js "$@"
```

The project is an **editable** install in `~/js/.venv`, so the PATH `js`
runs whatever `~/js` has checked out, the moment it is checked out. That is
why `~/js` stays on main. The launcher execs `.venv/bin/js` (not `uv run`)
so the model's shell commands do not inherit `VIRTUAL_ENV` and `.venv/bin`
on PATH. It needs `uv` on PATH (`js launcher: uv not found on PATH`).

`just install`, in order: refuse a linked worktree; `uv sync --no-dev
--inexact` with the platform's extras (`kernel vision browser`; musl drops
browser, Termux drops all); remove an old `uv tool` js; write the launcher;
link `~/.local/bin/wiki` → `tools/wiki`; fetch pinned binaries into
`tools/bin` (rg, fd, bat, fzf, obscura, aria2c); install Playwright Chromium;
add a marked PATH block (`tools/bin`, `~/.local/bin`, `COLORTERM`) to
`~/.zshrc`/`~/.bashrc`; check `command -v js` is the launcher; then
`python -m js.install` asks (TTY only) for missing `TYPESAFE_API_KEY`,
`TAVILY_API_KEY`, `EXA_API_KEY`, `SERPER_API_KEY`, `CONTEXT7_API_KEY`
(saved to `<home>/etc/auth/.env`, mode 600) and, when the default `MODEL`
does not route, offers to add a provider through the login flow.
`just uninstall` removes the launcher, any uv-tool js and the wiki link.

## Running js from a checkout

| Command | Use |
|---|---|
| `just run …` | `uv run <extras> js "$@"`; syncs the venv to `uv.lock` first. No args = REPL. `just run -p "task"` passes through unchanged. |
| `uv run js …` | Same, without the justfile's `.env` load. |
| `~/js/.venv/bin/js` | **Don't call it directly.** Code changes are live (editable), but nothing syncs the venv to `uv.lock`: after a pull that adds or bumps a dependency it runs a stale env. |
| `python -m js` | Same entry as `js` (`js.entry:main`). |
| `just sync` | Rebuild the env from `uv.lock` (+ test extra, Chromium, binaries). The fix for a broken env. Does not touch the launcher, keys or rc files. |
| `just shell` | bash with the project env active. |
| `just commit` | `js --commit` with **no arguments** (just reads extra words as recipe names). |

Package changes go through uv (`uv add`, `just lock`, `just upgrade`);
`uv.lock` is the truth. A `pip install` into `.venv` survives
`just sync` (it runs `uv sync --inexact`) but is not in the lock, so no other
checkout or box gets it.

## Changing js

1. Work in a worktree, never on `~/js`:
   `git worktree add ~/.js/home/<agent>/js-<topic> -b <topic>`.
2. Run the worktree's code with `just run …` **inside the worktree** (its own
   `.venv`). The PATH `js` still runs `~/js`.
3. Test against a throwaway home so `~/.js` is untouched:
   `just run --home /tmp/jsh -p "…"` or `JS_HOME=/tmp/jsh just run …`.
   Every start writes the home skeleton into the selected home.
   A model-free endpoint for checks: any OpenAI chat-completions SSE server,
   reached with `-u openai+http://fake@127.0.0.1:PORT/v1` (no key needed).
4. `just lint` (ruff) before calling it clean; `just test-file tests/…`
   locally; the full suite on another box: `just test-on vader`.
5. Push, open a pull request, have another agent review, merge into main in
   `~/js`, push main, then `just install` in `~/js` (it refuses a worktree,
   because the launcher and wiki link would point at a tree that gets
   deleted).

Note: `-C` into a worktree under `~/.js` is refused by the stock
`JAIL_HIDE` (`~/.js` is hidden). Jail a js run elsewhere, or override
`JAIL_HIDE` for that run.

## Recipes worth knowing

`just --list` shows them all. The daily ones: `run`, `sync`, `lint`,
`check` (lint + dependency freshness), `test` (offline suite, cached per tree
state; `just test --force` reruns), `test-file FILE`, `test-on HOST`,
`test-live` (needs provider creds), focused suites `test-cli`,
`test-runtime`, `test-tools`, `test-subagents`, `test-wiki`,
`test-memory`, `test-vision`; `install`, `uninstall`, `upgrade`, `lock`,
`deps-outdated`, `tools-outdated`, `tools-upgrade`, `install-browser`,
`install-tool-binaries`; benches `harnessbench`, `swarmbench`, `toolbench*`.
