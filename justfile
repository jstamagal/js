# js — task runner over uv.
#
# `uv run` auto-syncs the project env from uv.lock on every invocation, so the
# venv, the `js` console script, and all deps are always present and correct.
# You never activate a venv, never `pip install`, never call `.venv/bin/js`
# (that path breaks the moment the package isn't installed into the venv — the
# whole `.venv/bin/js` dance is what this file replaces). This justfile is the
# single workflow entry point for the repo.
#
# `just` with no arg lists recipes. Pass-through recipes (run/commit)
# forward everything after the recipe name, so `just run -p "summarize this"`
# reaches js unchanged.

set dotenv-load

# Every install carries the kernel, vision and browser extras. Playwright
# publishes no musllinux wheels, so a musl system goes without `browser`.
# Termux gets the base packages only.
termux := `if [ -n "${TERMUX_VERSION:-}" ]; then printf true; else case "${PREFIX:-}" in /data/*/com.termux/files/usr|/data/*/com.termux/files/usr/) printf true ;; *) printf false ;; esac; fi`
android := if termux == "true" { "true" } else { `if [ "$(uname -o 2>/dev/null)" = Android ]; then printf true; else printf false; fi` }
musl := `if ldd --version 2>&1 | grep -qi musl; then printf true; else printf false; fi`
extras := if android == "true" { "" } else if musl == "true" { "--extra kernel --extra vision" } else { "--extra kernel --extra vision --extra browser" }

# show all recipes (default when `just` is called with no argument)
default:
    @just --list

# ── run the harness ─────────────────────────────────────────────────────────

#   just run -p "summarize this repo"
#   just run commit
# run js — no args opens the REPL; any js flags/args pass through.
[positional-arguments]
run *args:
    uv run {{ extras }} js "$@"

# Commit workflow is deliberately plain: run `js --commit` from repo root.
# Do not pass -p, a target path, or a message; the commit agent inspects/stages/messages.
# No-arg convenience only. (Extra words after `just commit` are not forwarded —
# just parses them as more recipes to run.)
# run the commit agent (`js --commit`) — takes no arguments.
commit:
    uv run {{ extras }} js --commit

# ── env / deps ───────────────────────────────────────────────────────────────

# sync the project env from uv.lock, including the test extra. Also fetches the
# Chromium build and js's CLI tools, since a synced env whose tools cannot run
# is not actually synced.
# rebuild the env from uv.lock — the real fix for a broken venv.
sync:
    uv sync --inexact --extra test {{ extras }}
    just install-browser
    just tools
    just rust-build

# drop into a shell with the project env active (uv owns the venv).
shell:
    uv run {{ extras }} bash

# Set js up on this box, from nothing: install.sh does the tools (defaults/etc/tools),
# then `release`, then each tool's install hook. Flags: --full (the agent
# nice-to-haves too), --update (everything to its latest), --no-sudo, --yes.
#   just install   then   js -p "hi"   from anywhere
# set js and its tools up on this box (install.sh; --full --update --no-sudo --yes).
[no-exit-message]
[positional-arguments]
install *args:
    @sh install.sh "$@"

# Freeze HEAD before publishing it. Venv scripts embed their absolute path,
# so build in place and only move the current symlink. install.sh runs this.
# build this checkout into a release and point the js launcher at it.
[no-exit-message]
release:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "$(git rev-parse --git-dir)" != "$(git rev-parse --git-common-dir)" ]; then
        echo "!! js installs from its main checkout. Run: cd $(dirname "$(git rev-parse --git-common-dir)") && just install" >&2
        exit 1
    fi
    if [ "{{ android }}" = true ] && [ -z "${UV_FIND_LINKS:-}" ] && ! command -v rustc >/dev/null; then
        case "$(uname -m)" in
            armv7*|armv8l)
                echo "!! Some of js's Python packages have no download for 32-bit ARM Android." >&2
                echo "!! Put wheels of pydantic-core, jiter, rpds-py and PyYAML for your Python in a folder and set UV_FIND_LINKS to it." >&2
                exit 1 ;;
        esac
    fi
    repo="$(pwd -P)"
    root="$(realpath -m "${JS_RELEASE_ROOT:-$HOME/.local/share/js}")"
    launcher="${JS_LAUNCHER:-$HOME/.local/bin/js}"
    bin="$(dirname "$launcher")"
    marker="# js launcher written by just install"
    if [ ! -f "$repo/tools/env.sh" ]; then
        echo "!! js's tools are not installed yet. Run: just install" >&2
        exit 1
    fi
    . "$repo/tools/env.sh"
    mkdir -p "$root/releases" "$bin"
    exec 9<"$root/releases"
    flock 9
    if grep -qsF -- "--project \"$repo\"" "$launcher"; then
        # The launcher from before releases: its js runs from this checkout, whose files the pull changed.
        old="$(pgrep -u "$(id -u)" -f "^$repo/\.venv/bin/" | tr '\n' ' ' || true)"
        [ -z "$old" ] || echo "!! Close the js windows that are still open, their files changed. Their chats open again in the new js. Process: $old"
    fi
    commit="$(git rev-parse HEAD)"
    release="$root/releases/$(git rev-parse --short "$commit")"
    switch() {
        ln -sfn "$release" "$root/.current.$$"
        mv -Tf "$root/.current.$$" "$root/current"
        "$release/.venv/bin/python" "$release/scripts/prune-releases.py" "$root"
    }
    if [ -f "$release/.complete" ] && [ -x "$launcher" ] && grep -qF "$root/current" "$launcher"; then
        # One that went without the Rust parts may get them now.
        [ -f "$release/js/rust-build" ] || "$release/scripts/rust-build.sh" "$repo"
        switch
        exit 0
    fi
    if [ ! -f "$release/.complete" ]; then
        if [ -d "$release" ]; then rm -rf -- "$release"; fi
        mkdir "$release"
        git archive "$commit" | tar -x -C "$release"
        (
            cd "$release"
            trap 'exit 130' INT # else ^C ends one step and the next one runs
            unset UV_PROJECT_ENVIRONMENT CARGO_TARGET_DIR
            # uv's own Python, never the system's: a distro Python can be
            # built against libraries too old for it (Rocky 8's expat).
            export UV_PYTHON_PREFERENCE=only-managed UV_HTTP_RETRIES="${UV_HTTP_RETRIES:-5}"
            # Without --offline uv asks PyPI about packages it has. It fails when
            # one is missing here, and the second call says anything that is wrong.
            uv sync --quiet --offline --no-dev --inexact {{ extras }} 2>/dev/null ||
                uv sync --quiet --no-dev --inexact {{ extras }}
            # The CLI tools live once, in the checkout's tools/bin, put there
            # by install.sh through eget; every release points at them.
            mkdir -p tools
            ln -sfn "$repo/tools/bin" tools/bin
            scripts/rust-build.sh "$repo"
            # Chromium is browser_probe's alone; a box it cannot run on
            # (no libatomic, no nss) still gets js.
            just install-browser || echo "!! Chromium did not install, so browser_probe does not work. To try again: just install-browser" >&2
            # Python, js and all packages to bytecode, on every core: what is left
            # out, the first window compiles on one, which takes a Raspberry Pi 3 ten
            # seconds. The release before has most of it: a .pyc counts only with its
            # source's time and size. Only for folders that are here: a package this js
            # dropped would come back as an empty one that still imports. Not those beside
            # __editable___js_*.py, which says where js is, at the same size in each release.
            packages="$(echo "$PWD"/.venv/lib/python3*/site-packages)"
            (cd "$root/current"/.venv/lib/python3*/site-packages &&
                (cd "$packages" && find . -mindepth 1 -type d -exec printf '%s/__pycache__\0' {} +) |
                    xargs -0 cp -al --parents -t "$packages") 2>/dev/null || true
            stdlib="$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')"
            .venv/bin/python -m compileall -q -j 0 "$stdlib" "$PWD/js" "$packages" || true
            .venv/bin/js --help >/dev/null
            .venv/bin/python -m js.install
            touch .complete
        )
    fi
    # the uv tool install this recipe used to make; its shim sits where the
    # launcher goes.
    if [ -z "${JS_LAUNCHER:-}" ] && uv tool list 2>/dev/null | grep -q '^js '; then
        uv tool uninstall js
    fi
    if [ -e "$launcher" ] && ! grep -qF "$marker" "$launcher" 2>/dev/null; then
        echo "!! $launcher is some other program. Move it away, then run: just install" >&2
        exit 1
    fi
    tmp="$(mktemp "$bin/.js.XXXXXX")"
    cat > "$tmp" <<EOF
    #!/bin/sh
    $marker in $repo.
    release=\$(realpath "$root/current") || exit 1
    exec "\$release/.venv/bin/js" "\$@"
    EOF
    chmod 755 "$tmp"
    switch
    mv -f "$tmp" "$launcher"
    ln -sf "$root/current/tools/jswarm" "$bin/jswarm"
    if [ -n "${JS_LAUNCHER:-}" ]; then
        "$launcher" --help >/dev/null
        exit 0
    fi
    # verify the install took: the launcher starts this tree's js, and it is
    # the js PATH resolves.
    "$launcher" --help > /dev/null
    shim="$(command -v js || true)"
    if [ -n "$shim" ] && [ "$(realpath "$shim")" != "$(realpath "$launcher")" ]; then
        echo "!! js is installed as $launcher, but typing js runs $shim. Remove that one, or put $bin first on PATH." >&2
        exit 1
    fi

# A linked worktree borrows the main checkout's tools instead of downloading
# them again. The tools: rg fd bat fzf ast-grep aria2c obscura uv just nvim go
# node, and cc when the box has none.
# put js's CLI tools in tools/bin through install.sh and eget.
tools:
    #!/bin/sh
    set -eu
    main="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
    if [ "$main" != "$(pwd -P)" ] && [ -x "$main/tools/bin/eget" ]; then
        [ -L tools/bin ] || { [ ! -e tools/bin ] || rm -rf tools/bin; ln -s "$main/tools/bin" tools/bin; }
        exit 0
    fi
    [ -x tools/bin/eget ] || sh install.sh --tools --yes --no-sudo

# update every tool in tools/bin to its latest release.
tools-update:
    @sh install.sh --tools --update --yes --no-sudo

# The `browser` extra installs the playwright PYTHON package; the browser
# itself is a separate ~114MB download into ~/.cache/ms-playwright. Without it
# browser_probe fails at runtime with "Executable doesn't exist" even though
# the import succeeds. With the browser there it asks no network, and still has
# to run: Playwright deletes a browser that no venv has claimed this way.
# Skipped on musl and Termux, where the extra is not installed.
# download the Chromium build browser_probe drives.
install-browser:
    #!/usr/bin/env bash
    set -euo pipefail
    case " {{ extras }} " in
        *" browser "*) ;;
        *) echo "browser_probe does not work on this system: Playwright has no build for it."; exit 0 ;;
    esac
    said="$(uv run --quiet --frozen --no-dev {{ extras }} python -m playwright install chromium 2>&1)" || { echo "$said" >&2; exit 1; }

# remove the js launcher, the links beside it and the Tab completion `just install`
# made, and a uv tool install of js from before the launcher.
uninstall:
    #!/usr/bin/env bash
    set -euo pipefail
    launcher="${JS_LAUNCHER:-$HOME/.local/bin/js}"
    root="$(realpath -m "${JS_RELEASE_ROOT:-$HOME/.local/share/js}")"
    if grep -qF "# js launcher written by just install" "$launcher" 2>/dev/null; then
        rm -f "$launcher"
    fi
    if [ -z "${JS_LAUNCHER:-}" ] && uv tool list 2>/dev/null | grep -q '^js '; then
        uv tool uninstall js
    fi
    link="$(dirname "$launcher")/jswarm"
    case "$(readlink "$link" || true)" in
        "$(pwd -P)/tools/jswarm"|"$root/current/tools/jswarm") rm -f "$link" ;;
    esac
    for script in "$HOME/.local/share/bash-completion/completions/js" \
        "$HOME/.local/share/zsh/site-functions/_js" "$HOME/.config/fish/completions/js.fish"; do
        if grep -qF 'written by `js completions' "$script" 2>/dev/null; then rm -f "$script"; fi
    done

# ── rust (rust/: a Cargo workspace; js runs its js-sessions and js-term and loads its js-files) ──
# js-term is ptyd's engine, whose Ghostty VT core builds with Zig 0.15.2 only:
# scripts/ghostty-zig.sh finds it or fetches it once, and these recipes put it
# first on PATH for cargo alone.

# put the Rust parts of js into tools/bin, downloaded or compiled when no kept ones are of the same source.
[no-exit-message]
rust-build:
    @scripts/rust-build.sh

# the Rust tests.
rust-test:
    zig="$(scripts/ghostty-zig.sh)" && PATH="$zig:$PATH" cargo test --release --locked --manifest-path rust/Cargo.toml

# cargo fmt --check, and clippy with warnings as errors.
rust-lint:
    cargo fmt --manifest-path rust/Cargo.toml --all --check
    zig="$(scripts/ghostty-zig.sh)" && PATH="$zig:$PATH" cargo clippy --release --locked --manifest-path rust/Cargo.toml --all-targets -- -D warnings

# ── testing ─────────────────────────────────────────────────────────────────

# Which tests that is: scripts/affected_tests.py. With arguments, pytest runs
# those instead: just test tests/test_picker.py, just test -k compaction.
# A few files run in one process; more run on a quarter of the CPU threads,
# one such run at a time on the machine (tests/conftest.py).
# test what this checkout changes against main, or the tests you name.
[positional-arguments]
test *args:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ $# -eq 0 ]; then
        picked="$(python3 scripts/affected_tests.py)"
        if [ -z "$picked" ]; then
            echo "Nothing to test: no test covers what this checkout changes against main."
            exit 0
        fi
        mapfile -t files <<<"$picked"
        printf '  %s\n' "${files[@]}"
        set -- "${files[@]}"
    fi
    uv run --extra test pytest -q -p no:cacheprovider "$@"

# The offline suite: everything but the live markers. Once per change, by
# whoever lands it, after the merge; not by each worker. Cached per tree
# state: an unchanged tree replays the last run, and --force reruns.
# the whole offline suite, once before a change lands (--force reruns).
[positional-arguments]
test-all *args:
    #!/usr/bin/env bash
    set -euo pipefail
    cache_args=()
    pytest_args=()
    for arg in "$@"; do
        if [[ "$arg" == "--force" ]]; then
            cache_args=(--force)
        else
            pytest_args+=("$arg")
        fi
    done
    scripts/cached-test.sh "${cache_args[@]}" uv run --extra test pytest -q -p no:cacheprovider "${pytest_args[@]}"

# run one test file or node. e.g. just test-file tests/test_picker.py
[positional-arguments]
test-file file:
    uv run --extra test pytest -q "$1"

# run tests by pytest marker. e.g. just test-mark "not ai_provider"
[positional-arguments]
test-mark marker:
    uv run --extra test pytest -q -m "$1"

# live ai_provider suite — needs configured provider creds or a local
# OpenAI-compatible endpoint. e.g. AI_GATEWAY_API_KEY=... just test-live
# live ai_provider suite — needs provider creds or a local endpoint.
test-live:
    uv run --extra test pytest -q -m "ai_provider or live" tests/test_real_integrations.py tests/test_browse_obscura.py tests/test_browse_http_status.py tests/test_browse_delayed.py

# live vision suite — needs ollama + a pulled vision model. default gemma4:e4b,
# override with JS_VISION_TEST_MODEL=<tag>. e.g. just test-vision
# live vision suite — needs ollama with a vision model pulled.
test-vision:
    uv run --extra test pytest -q -m vision tests/test_real_integrations.py

# focused suites — mirror the groups in docs/testing-and-development.md
# tool descriptions + per-agent tool surface
test-tools:
    uv run --extra test pytest -q tests/test_tool_descriptions.py tests/test_agent_tool_surface.py
# runtime loop: offline integration, tool runtime smoke, and the turn_* modules
test-runtime:
    uv run --extra test pytest -q tests/test_runtime_offline_integration.py tests/test_tool_runtime_smoke.py tests/test_turn_stream.py tests/test_turn_surface.py tests/test_turn_budget.py tests/test_turn_call.py
# subagent isolation
test-subagents:
    uv run --extra test pytest -q tests/test_subagent_isolation.py
# -p prompt mode + REPL harness
test-cli:
    uv run --extra test pytest -q tests/test_cli_prompt_mode.py tests/test_repl_harness.py
# memory + config harness
test-memory:
    uv run --extra test pytest -q tests/test_memory_config_harness.py

# ── quality ─────────────────────────────────────────────────────────────────
# ruff lives in the dev dependency-group, so `uv sync` installs it and it's on
# PATH inside the project env — js agents calling the shell tool can run
# `ruff check` / `ruff format` directly. config lives in pyproject ([tool.ruff]);
# the justfile only says what to run. mypy was tried and dropped: it flooded the
# dynamic codebase (ToolContext dynamic attrs, **kwargs splats, implicit
# optionals) with ~115 unactionable errors — not a useful gate here.

# days since uv.lock last changed; at this many the freshness gate fails.
# Days, not commits: a busy afternoon puts 20 commits on top of a lock that
# was relocked that morning, and a commit count calls that stale.
deps-stale-days := "14"

# ruff check: errors + pyflakes (defaults) + pyupgrade.
lint:
    uv run {{ extras }} ruff check .

# apply ruff's safe auto-fixes (dequote annotations, deprecated-import updates,
# lru_cache->cache, etc.). does NOT remove unused imports (those may be
# re-exports — needs --unsafe-fixes + your judgment) and does NOT reformat.
# apply ruff's safe auto-fixes only — no import removal, no reformat.
fix:
    uv run {{ extras }} ruff check --fix .

# ruff format in place. one-time full-repo adoption: rewrites ~110 files and
# collapses intentional comment alignment — run deliberately, review the diff,
# only if you want ruff's formatting.
# ruff format the whole repo in place — deliberate; review the diff.
format:
    uv run {{ extras }} ruff format .

# fail once uv.lock has gone deps-stale-days without changing.
deps-fresh:
    #!/usr/bin/env bash
    set -euo pipefail
    limit="{{ deps-stale-days }}"
    # an empty hash means uv.lock has never been committed: stale by definition.
    changed="$(git log -1 --format=%ct -- uv.lock 2>/dev/null || true)"
    if [ -z "$changed" ]; then
        echo "uv.lock is not committed: run \`just upgrade\`, then run the suites and bump the version in pyproject.toml." >&2
        exit 1
    fi
    days=$(( ( $(date +%s) - changed ) / 86400 ))
    if [ "$days" -ge "$limit" ]; then
        echo "uv.lock has not changed in $days days (limit $limit): run \`just upgrade\` and \`just tools-update\`, then run the suites and bump the version in pyproject.toml." >&2
        exit 1
    fi
    echo "deps fresh (uv.lock changed $days days ago)."

# quality gate = lint + rust lint + dependency freshness. stops at the first failure.
check: lint rust-lint deps-fresh
    @echo "quality ok."

# ── diagnostics ──────────────────────────────────────────────────────────────

# per-tool byte cost of model-facing descriptions and parameter schemas.
# forwards args: just tool-bytes --surface shell
[positional-arguments]
tool-bytes *args:
    uv run {{ extras }} python -m js.tooldiag "$@"

# ── build / lockfile / housekeeping ─────────────────────────────────────────

# build sdist + wheel into dist/. The wheel is for this kind of machine: it carries the Rust parts.
build:
    uv build --sdist
    uv build --wheel

# relock deps against the current pyproject (no version upgrades).
lock:
    uv lock

# relock and bump every dep to the latest allowed by pyproject constraints.
upgrade:
    uv lock --upgrade

# show what an upgrade would change, without changing anything.
deps-outdated:
    uv lock --upgrade --dry-run

# list the tools in tools/bin that trail their project's latest release.
tools-outdated:
    EGET_CONFIG_DIR="$PWD/tools/eget" tools/bin/eget update --check

# remove all generated/local build state (all of it is gitignored).
clean:
    -rm -rf build dist .coverage coverage.xml htmlcov .pytest_cache .ruff_cache
    -find . -type d -name __pycache__ -prune -exec rm -rf {} +
    -find . -type d -name '*.egg-info' -exec rm -rf {} +
    @echo "cleaned."

# ── swarm bench (bench/swarm) ───────────────────────────────────────────────

# js's own cost per agent against a fake model: just swarmbench swarm 100
[positional-arguments]
swarmbench *args:
    uv run python bench/swarm/run.py "$@"

# ── JS Mark (bench/jsmark, docs/jsmark.md) ──────────────────────────────────

# the js benchmark, on the freer of the owner's machines (--on NAME picks one):
# every mark, or one (--mark tool), one test (--test tool.read --target 400),
# another commit (--commit REV --against REV). `just jsmark --help` for the rest.
[positional-arguments]
jsmark *args:
    uv run {{ extras }} python bench/jsmark/run.py "$@"

# ── eval dashboard (bench/evaldash) ─────────────────────────────────────────

# watch an eval run live in the browser; prints the URL. No run: a sample run
#   just evaldash ~/path/to/run      just evaldash --host 0.0.0.0 RUN
[positional-arguments]
evaldash *args:
    uv run python bench/evaldash/serve.py "$@"

# render a finished run to RUN/dashboard.mp4, headless; prints its path and URL
#   just evaldash-video RUN --speed 4
[positional-arguments]
evaldash-video *args:
    uv run --extra browser python bench/evaldash/export.py "$@"

# ── tool bench (bench/toolbench) ────────────────────────────────────────────

# build the sandbox image: js wheel + rg/fd + python/node/go toolchains
toolbench-image:
    mkdir -p bench/toolbench/wheel && find bench/toolbench/wheel -name '*.whl' -delete
    uv build --wheel --out-dir bench/toolbench/wheel
    docker build -t js-toolbench:latest -f bench/toolbench/Dockerfile bench/toolbench

# mine and print the tasks each suite repo yields; no model, no sandbox
[positional-arguments]
toolbench-mine *args:
    uv run python bench/toolbench/run.py --mine "$@"

# prove the plumbing: RepoRacer's fake agents through the sandbox on one task
[positional-arguments]
toolbench-smoke *args:
    uv run python bench/toolbench/run.py --agents fake-success,fake-noop --tasks 1 --repos click "$@"

# the A/B: default agents (slim vs stock js) on every suite repo
[positional-arguments]
toolbench *args:
    uv run python bench/toolbench/run.py "$@"

# rebuild the summary of a finished run: just toolbench-report bench/toolbench/results/<stamp>
[positional-arguments]
toolbench-report dir:
    uv run python bench/toolbench/run.py --report "$1"
