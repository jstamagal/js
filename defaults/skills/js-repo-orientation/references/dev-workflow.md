# Working on js: recipes, tests, the change workflow, beads

## The justfile recipes that matter

`just` alone lists every recipe. uv owns the venv (`uv.lock` is the truth);
never `pip install` into `.venv` (the package is in no lock, so no other
checkout or box has it; `uv add` it) and never run `.venv/bin/js` directly.

| Recipe | What it does |
|---|---|
| `just sync` | `uv sync --inexact --extra test` plus the platform's extras (kernel, vision, browser; no browser on musl, none on Android), then `install-browser` and `install-tool-binaries`. **The fix for a broken env.** |
| `just run ARGS…` | `uv run … js "$@"`: this checkout's js. `just run` alone opens the REPL on a terminal; `just run -p "hi"`. |
| `just lint` | `ruff check .` (rules `E4 E7 E9 F UP I`, line length 100, `.scratch` excluded). The gate. |
| `just fix` | Safe ruff auto-fixes only. `just format` reformats the whole repo; do not run it as part of a change. |
| `just check` | `lint` then `deps-fresh` (fails when `uv.lock` is 14+ days old). |
| `just test [--force] [pytest args]` | The offline suite, cached per tree state (see below). |
| `just test-on HOST [pytest args]` | The offline suite on another host from a copy of this checkout. |
| `just test-file PATH[::NODE]` | One file or node; takes exactly one argument, so it cannot pass `-n0` (runs with all cores). |
| `just test-mark EXPR` | By marker. |
| `just test-tools`, `test-runtime`, `test-subagents`, `test-cli`, `test-memory`, `test-wiki` | Focused suites (named files). |
| `just test-live`, `just test-vision` | Live suites: real provider creds / ollama vision model. |
| `just install` | Writes the `~/.local/bin/js` launcher for **this** checkout, the `wiki` symlink, managed binaries, Chromium, the PATH block in rc files, then asks for missing keys. Refuses from a linked worktree. |
| `just upgrade` / `just lock` / `just deps-outdated` | Relock with upgrades / without / dry run. |
| `just tools-outdated` / `just tools-upgrade` | Managed binary pins (`js/tool_releases.json`). |
| `just tool-bytes [--surface X]` | Byte cost of each tool description and schema. |
| `just migrate-agents [--apply] [ROOT…]` | Old agent manifests -> `agent.yaml`. |
| `just commit` | `js --commit` from the repo root (the commit agent). |
| `just swarmbench`, `just toolbench*` | Benchmarks in `bench/swarm`, `bench/toolbench` (results in `bench/toolbench/results/`, gitignored). The harness benchmark is gone; what it found about js's own costs is `docs/performance.md`. |
| `just skills-diff [UPSTREAM]` | Diff stock skills against their `SOURCE:` upstream. |

## The test suite

Layout:

- `tests/test_*.py`: about 400 files, flat, mostly named after the module or
  behaviour they pin (`test_session_picker.py`, `test_steering.py`). Find the
  tests for a module with `rg -l 'from js import .*\bMODULE\b|js\.MODULE' tests`
  or `ls tests | rg MODULE`.
- `tests/conftest.py`: autouse fixtures that make every test hermetic: `HOME`
  is a fresh `tmp_path` (so the js home is `tmp_path/.js`), every `JS_*` and
  `TYPESAFE_*` env var is removed, the XDG config/data/cache/state vars are
  cleared and `XDG_RUNTIME_DIR` is a fresh private directory, `paths._HOME` and
  `paths._ISOLATE` are reset, the jail is left, held homes are released, and
  the models.dev catalog is a local copy with downloads made to raise. Playwright
  and rustup keep pointing at the real caches when those exist and no override
  is set. Use the `home_model_catalog`
  fixture when a test starts a js subprocess.
- Helpers (imported as top-level modules: `from turn_driver import one_turn`,
  **not** `from tests.turn_driver`; there is no `tests/__init__.py`, pytest puts
  `tests/` itself on `sys.path`, and `from tests…` fails with a
  `ModuleNotFoundError`):
  - `turn_driver.py`: one turn through `runtime.run_turn_async` with a scripted
    model (`one_turn`, `run`, `run_async`), or a whole command line through
    `cli.main` (`js`). Read history, each model call's input, the flight log.
  - `repl_driver.py`: the REPL headless (`stub_screen`, `run_async`,
    `type_into_js`, `turn_stub`, `record_turns`).
  - `tool_loading.py` (`after_loading`), `session_marks.py`
    (`append_compaction_mark`), `jail_probe.py` (`needs_bwrap`),
    `fake_lsp_server.py`.
  - `fixtures/` (recorded SSE streams, provider routes, a fake MCP stdio
    server, a session journal), `compaction_harness/`.
- Markers: `e2e`, `ai_provider`, `vision`, `live`. All four are excluded by
  default.

**pytest is parallel by default.** `pyproject.toml` sets
`addopts = "-m 'not ai_provider and not vision and not e2e and not live' -n logical --dist worksteal"`,
so plain `pytest`, `just test-file` and the command in `AGENTS.md` start one
xdist worker per logical core even for one test. On a 32-thread box a
27-test file took 0.5 s wall with `-n0` and 1.8 s wall / 24 s CPU without it.
For a focused run, pass `-n0`:

```sh
uv run --extra test --extra browser pytest -q -n0 tests/test_steering.py
uv run --extra test --extra browser pytest -q -n0 tests/test_foo.py::test_bar
uv run --extra test pytest -q -n0 -k compaction tests/test_conversation.py
```

**Where the full suite runs.** The owner works at yoda's screen, so the full
suite does not run on yoda. Run it on vader:

```sh
just test-on vader            # ~2 minutes; extra args go to pytest
```

`scripts/test-on.sh` copies tracked and untracked-unignored files (minus the
project `.js/`) to `~/.js/home/js-test-<dirname>` on the host (or
`~/.js/work/…` on a host whose home predates `var/`), then runs
`uv run --extra test --extra browser pytest -q -p no:cacheprovider` there.
It exports `JS_TEST_WORKERS`, but nothing reads that variable; the worker
count is the `-n logical` from `pyproject.toml`.

**`just test` is cached.** `scripts/cached-test.sh` keys a run on HEAD + the
working-tree diff + the command; an unchanged tree replays the last output
and exit code with a `== cached run` line. `just test --force` reruns. A red
run ends with the failing node ids and "Fix the code, not the test".

What tests pin (from AGENTS.md): what must be true for the code to be correct,
never wording, presentation or styling. Do not delete, skip or weaken a test
to get green.

Lint before calling anything clean: `just lint`. Skip tests for a change that
is only words (a description, a schema text).

## The change workflow

1. **Never work on a branch in `~/js`.** The `js` on PATH is a launcher that
   runs whatever `~/js` has checked out, so a branch there changes the owner's
   js. Make a worktree in your agent workspace:

   ```sh
   git -C ~/js worktree add ~/.js/home/<agent>/js-<topic> -b <topic>
   cd ~/.js/home/<agent>/js-<topic>
   just sync        # the worktree gets its own .venv
   ```

   `git -C ~/js worktree list` shows the existing ones.
2. Change, `just lint`, focused tests with `-n0`, then `just test-on vader`.
3. Commit as John Stamagal <jstamagal@gmail.com>. Push the branch and open a
   pull request (`gh pr create`); an agent that did not write the change
   reviews it before merge. Work that stops short (waiting on the owner,
   interrupted) is still pushed with a PR saying what is done and what is left.
4. **Done = merged, pushed, installed**:

   ```sh
   git -C ~/js merge <topic>        # ~/js stays on main
   git -C ~/js push origin main
   cd ~/js && just install          # refuses to run in a worktree
   ```

   Other machines pick it up with a pull (their launcher re-syncs the venv on
   every start).

Dependencies are not pinned with `==`; an upper bound needs the
incompatibility it guards named beside it. Bumping is a chore: `just upgrade`,
`just tools-upgrade`, run the suites, bump `version` in `pyproject.toml`.

## Issues: beads (`bd`)

Issues are beads, not GitHub Issues (the pages under `docs/agents/` that say
GitHub are stale). The database is `~/js/.beads` (embedded Dolt, prefix `js-`,
remote on DoltHub); `bd` finds it from any worktree of the repo
(`bd where` prints it).

```sh
bd ready                      # open, unblocked work, by priority
bd show js-26ei               # spec and acceptance
bd show js-26ei --json        # raw text: rich rendering can swallow markdown punctuation
bd create "Title" -d "..." -t bug -p 1
bd close js-26ei
bd sync                       # pull, check conflicts, repair blocked flags, push; after a batch
bd search "compaction"        # titles and ids, closed issues included
bd children js-26ei
```

Never `bd delete` a child id (`js-x.N`): it can take the parent epic with it.
Commits that close a bead name it, in the subject (`js-y3c.8: cut session tagging`) or the body.
Do not write the owner's chat (names, moods, personal remarks) into beads,
tests, comments or commits.

`.scratch/` (gitignored) is for a reproduction you are still building, not
a backlog; nobody reads it. Leave `toolsweep-*` artifacts alone unless asked.
Design docs live under `~/.js/home/`.
