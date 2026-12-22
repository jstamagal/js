# Testing And Development

The test suite is designed to exercise public harness behavior: CLI dispatch,
runtime tool loops, registry surfaces, subagent isolation, memory, wiki tools, and live proxy paths.

## Install Test Dependencies

```bash
UV_PROJECT_ENVIRONMENT=/tmp/js-private-venv just sync
```

The `test` extra includes the kernel, vision and browser packages. `just sync`
also fetches js's CLI binaries and the Chromium build the browser-probe tests
drive; `just install-browser` fetches Chromium on its own. Without it those
tests skip rather than fail.

The `test` extra needs a platform Playwright supports (not Android or musl).

Use a distinct `UV_PROJECT_ENVIRONMENT` for each checkout/audit, including on
subsequent uv/just commands. Sharing an editable environment lets another
checkout redirect imports and console scripts. Do not provision toolkit
executables with pip; those belong to the managed toolkit installer.

Offline tests use an autouse profile fixture: HOME is temporary, inherited XDG
overrides and JS configuration overrides are removed, and the runtime directory
is private. Tests can set explicit temporary overrides after fixture setup.
Subprocesses inherit this isolation. Also isolate HOME/XDG in the invoking shell
to protect import-time code before fixtures run; never use real session paths
to reproduce an inherited-path failure.

Playwright's Python package does not include its browser executable. Provision
the matching browser revision explicitly into a private managed cache (this is
a large download; obtain approval in resource-constrained environments):

```bash
UV_PROJECT_ENVIRONMENT=/tmp/js-private-venv \
PLAYWRIGHT_BROWSERS_PATH=/tmp/js-private-browsers \
uv run --extra browser python -m playwright install chromium --only-shell
```

Use that same `PLAYWRIGHT_BROWSERS_PATH` on browser test commands. An existing
matching cache can instead be copied into the private directory without a
download. Do not use `--with-deps` or install system packages. A missing browser
is a setup failure, not a reason to remove assertions or skip browser coverage.

For example:

```bash
uv run pytest --version
```

## Testing A Change

```bash
just test                              # the tests this checkout's change touches
just test tests/test_picker.py         # the ones you name; any pytest arguments
```

With no arguments, `scripts/affected_tests.py` compares the checkout with where
it left main (commits, uncommitted edits, new files), finds the functions and
names whose code differs, and picks the test files that name them. Its
docstring has the rules. It finds the tests written for the changed code, not
every test the change could break: the whole suite does that.

## Main Offline Suite

`just test-all`, once per change, by whoever lands it, after the merge.

```bash
uv run --extra test pytest -q -m "not ai_provider and not vision and not e2e and not live" -p no:cacheprovider -n auto --dist worksteal
```

`just test-all` runs exactly that, through `scripts/cached-test.sh`: a run on the
same HEAD, working-tree diff and command replays the last run's output and
exit code, and `just test-all --force` reruns.

How many processes a run starts is decided in `tests/conftest.py`, for bare
`pytest` too. Up to eight named files run in one process. Anything more runs on
a quarter of the CPU threads (at least two), at a lower priority, and one such
run at a time on the machine: a second one waits for the first, whichever
checkout it is in. `-n N` names another count.

A linked worktree whose `rust/` is the main checkout's copies the Rust binaries
built there instead of compiling its own. `--dist worksteal` lets
an idle worker take queued tests from a busy one; without it, xdist hands each
worker a run of neighbouring tests up front, and one worker ends up alone with
all of `test_kernel_toolbox.py`'s real Jupyter kernels long after the others
are done. Pass `-n0` when a failure needs readable interleaved output.

## Focused Suites

Tool descriptions and canonical surface:

```bash
pytest -q tests/test_tool_descriptions.py tests/test_agent_tool_surface.py
```

Runtime and tool smoke tests:

```bash
pytest -q tests/test_runtime_offline_integration.py tests/test_tool_runtime_smoke.py tests/test_turn_stream.py tests/test_turn_surface.py tests/test_turn_budget.py tests/test_turn_call.py
```

Subagents:

```bash
pytest -q tests/test_subagent_isolation.py
```

CLI modes:

```bash
pytest -q tests/test_cli_prompt_mode.py tests/test_repl_harness.py
```

Memory/config:

```bash
pytest -q tests/test_memory_config_harness.py
```

Wiki:

```bash
pytest -q tests/test_wiki_native_tools.py
```

## Live Tests

Tests marked `ai_provider` require configured `ai-python` provider credentials
or a local OpenAI-compatible endpoint:

```bash
AI_GATEWAY_API_KEY=... python -m pytest -m ai_provider tests/test_real_integrations.py
```

Vision tests require a reachable local vision model and image dependencies.

```bash
JS_PROVIDER=openai JS_BASE_URL=http://localhost:11434/v1 JS_API_KEY=ollama JS_VISION_TEST_MODEL=gemma4:e4b python -m pytest -m vision tests/test_real_integrations.py::test_live_vision_model_reads_image_through_real_message_path
```

Declared in `pyproject.toml`:

- `e2e`: complete user-visible runtime path.
- `ai_provider`: requires configured `ai-python` provider credentials or local endpoint.
- `vision`: requires local vision model and Pillow.
- `live`: drives a real browser or network endpoint.

## Quality Gate

`just check` runs `lint` and the dependency-freshness gate: it fails once
`uv.lock` has gone 14 days without changing, with a prompt to run `just upgrade`
and `install.sh --update`, rerun the suites, and bump the version in
`pyproject.toml`. Raise the limit for a one-off run with
`just --set deps-stale-days 30 check`.

## Current Coverage Areas

The offline suite covers:

- CLI prompt mode, pipe mode, debug-file forwarding, reasoning/maxout overrides.
- `js --commit` default cwd, target dir, stdin/operator context, invalid combos.
- REPL `/new` and rollback behavior.
- Config env parsing and documented bytes env names.
- Session path confinement.
- Runtime context cap hydration.
- Claude provider-facing names with canonical persisted history.
- Repeated tool errors and repeated calls: reminders, never a turn's end.
- Filesystem read/write/patch/remove/undo behavior, including multi-edit atomicity.
- Image result dehydration.
- Registry generation and tool selector behavior.
- Tool description file coverage.
- Subagent context/session/tool-surface isolation.
- Parallel subagent sibling failure preservation.
- Wiki conversion, guarded page writes, and ordered closeout.

## Development Style

Test the function that does the thing:

- `cli.main()` only for what main itself does: argument parsing and
  validation, reading stdin into the prompt, dispatch to a mode, and what a
  launch sets up. A `/command` goes through `repl_commands.handle_command`, a
  one-shot prompt through `prompt_run.run`, and a REPL session through
  `tests/repl_driver.py` (`run_async` runs a `repl.Repl` over a stub screen).
- `runtime.run_turn_async()`, through `tests/turn_driver.py`, with fake
  `js.model_client.stream_model_async` stubs for runtime behavior.
- real tool handlers with `ToolContext(tmp_path)` for tool behavior.
- `tmp_path` for filesystem isolation.

Assert on behavior, not on the operator's wording: a message printed to the
terminal is checked for having been printed and for the data it carries (a
path, a name, a count), not its phrasing. Text a model or a program reads is
a contract and is matched exactly: tool results, tool descriptions,
commit_helper output, JSON payloads, the `-p` answer on stdout.

The offline suite touches no network. `tests/conftest.py` gives every test
its own HOME and points the models.dev catalog at one local copy per worker;
a js subprocess started in the test's HOME also needs the
`home_model_catalog` fixture. A test waits on an event or a gate file, not
on the clock: tool waits that exist to be outlasted (`ToolContext.
kernel_wait_seconds`, `capped_process.READER_GRACE_S`) are shortened in the
test instead of slept through.

This project intentionally favors granular commits:

- implementation fixes separate from broad test additions
- docs separate from code and tests
- no compatibility churn unless explicitly intended

Do not include generated local state such as sessions, caches, `.venv`, or
unrelated lockfiles unless the repo intentionally starts tracking them.
