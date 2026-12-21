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
#   just run --commit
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
# Chromium build and js's CLI binaries, since a synced env whose tools cannot
# run is not actually synced.
# rebuild the env from uv.lock — the real fix for a broken venv.
sync:
    uv sync --inexact --extra test {{ extras }}
    just install-browser
    just install-tool-binaries

# drop into a shell with the project env active (uv owns the venv).
shell:
    uv run {{ extras }} bash

# Freeze HEAD before publishing it. Venv scripts embed their absolute path,
# so build in place and only move the current symlink.
#   just install   then   js -p "hi"   from anywhere
# set js up on this box: launcher, binaries, missing keys and default model.
install:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "$(git rev-parse --git-dir)" != "$(git rev-parse --git-common-dir)" ]; then
        echo "!! this is a linked git worktree — run 'just install' from the main checkout:" >&2
        echo "!!   $(dirname "$(git rev-parse --git-common-dir)")" >&2
        exit 1
    fi
    if [ "{{ android }}" = true ] && [ -z "${UV_FIND_LINKS:-}" ] && ! command -v rustc >/dev/null; then
        case "$(uname -m)" in
            armv7*|armv8l)
                echo "!! 32-bit ARM Android needs native wheels matching your Python and ABI." >&2
                echo "!! Set UV_FIND_LINKS to a wheelhouse including pydantic-core, jiter, rpds-py and PyYAML." >&2
                exit 1 ;;
        esac
    fi
    repo="$(pwd -P)"
    root="$(realpath -m "${JS_RELEASE_ROOT:-$HOME/.local/share/js}")"
    launcher="${JS_LAUNCHER:-$HOME/.local/bin/js}"
    bin="$(dirname "$launcher")"
    wiki="$bin/wiki"
    marker="# js launcher written by just install"
    if [ -e "$wiki" ] || [ -L "$wiki" ]; then
        case "$(readlink "$wiki" || true)" in
            "$repo/tools/wiki"|"$root/current/tools/wiki") ;;
            *) echo "!! $wiki is not this checkout's wiki symlink — remove it and rerun" >&2; exit 1 ;;
        esac
    fi
    mkdir -p "$root/releases" "$bin"
    exec 9<"$root/releases"
    flock 9
    commit="$(git rev-parse HEAD)"
    release="$root/releases/$(git rev-parse --short "$commit")"
    switch() {
        ln -sfn "$release" "$root/.current.$$"
        mv -Tf "$root/.current.$$" "$root/current"
        "$release/.venv/bin/python" "$release/scripts/prune-releases.py" "$root"
    }
    if [ -f "$release/.complete" ] && [ -x "$launcher" ] && grep -qF "$root/current" "$launcher"; then
        switch
        exit 0
    fi
    if [ ! -f "$release/.complete" ]; then
        if [ -d "$release" ]; then rm -rf -- "$release"; fi
        mkdir "$release"
        git archive "$commit" | tar -x -C "$release"
        (
            cd "$release"
            unset UV_PROJECT_ENVIRONMENT CARGO_TARGET_DIR
            UV_HTTP_RETRIES="${UV_HTTP_RETRIES:-5}" uv sync --no-dev --inexact {{ extras }}
            rust=rust/target/release
            if [ -x "$repo/$rust/js-term" ] && [ -x "$repo/$rust/js-sessions" ] &&
                git -C "$repo" diff --quiet "$commit" -- rust &&
                [ -z "$(git -C "$repo" ls-files --others --exclude-standard -- rust)" ]; then
                mkdir -p "$rust"
                cp "$repo/$rust/"{js-term,js-sessions} "$rust/"
            else
                just rust-build
            fi
            # Reuse cached downloads; the installer verifies their pinned hashes.
            if [ -d "$repo/tools/bin/.archives" ]; then
                mkdir -p tools/bin
                cp -R "$repo/tools/bin/.archives" tools/bin/
            fi
            if ! just install-tool-binaries; then
                [ "{{ termux }}" = true ] || exit 1
            fi
            just install-browser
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
        echo "!! $launcher is not a js launcher — remove it and rerun" >&2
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
    ln -sf "$root/current/tools/wiki" "$wiki"
    ln -sf "$root/current/tools/jswarm" "$bin/jswarm"
    if [ -n "${JS_LAUNCHER:-}" ]; then
        "$launcher" --help >/dev/null
        exit 0
    fi
    # put the managed binaries on the operator's PATH too. js itself resolves
    # them by absolute path, but fd/bat/fzf are downloaded for a human and for
    # other agents to call by name, and hunting for them is the whole problem.
    # One marked block per rc file, appended once; ~/.local/bin joins it when
    # it is not on PATH already.
    case ":$PATH:" in
        *":$bin:"*) bin_line="" ;;
        *) bin_line="export PATH=\"$bin:\$PATH\"" ;;
    esac
    for rc in "$HOME/.zshrc" "$HOME/.bashrc"; do
        [ -f "$rc" ] || continue
        if grep -q '# js tools PATH block begin' "$rc"; then
            sed -i "/# js tools PATH block begin/,/# js tools PATH block end/s|$repo/tools/bin|$root/current/tools/bin|" "$rc"
            if ! grep -q 'COLORTERM=truecolor' "$rc"; then
                sed -i '/# js tools PATH block end/i export COLORTERM=truecolor' "$rc"
                echo "added COLORTERM=truecolor to the js block in $rc"
            fi
            if [ -n "$bin_line" ] && ! grep -qF "$bin_line" "$rc"; then
                sed -i "/# js tools PATH block end/i $bin_line" "$rc"
                echo "added $bin to the js block in $rc"
            fi
            echo "ok: $rc has the js tools PATH block"
            continue
        fi
        {
            echo ''
            echo '# js tools PATH block begin'
            echo "export PATH=\"$root/current/tools/bin:\$PATH\""
            [ -z "$bin_line" ] || echo "$bin_line"
            echo 'export COLORTERM=truecolor'
            echo '# js tools PATH block end'
        } >> "$rc"
        echo "added the js tools PATH block to $rc"
    done
    # verify the install took: the launcher starts this tree's js, and it is
    # the js PATH resolves.
    "$launcher" --help > /dev/null
    if [ -n "$bin_line" ]; then
        echo "ok: $launcher runs $release/.venv/bin/js; open a new shell to put $bin on PATH"
    else
        shim="$(command -v js || true)"
        if [ "$shim" != "$launcher" ]; then
            echo "!! js on PATH is $shim, not $launcher — remove it or put $bin first on PATH" >&2
            exit 1
        fi
        echo "ok: $launcher runs $release/.venv/bin/js"
    fi

# Install CLI binaries into tools/bin: native pkg tools on Termux, otherwise
# pinned, checksummed downloads bootstrapped by managed aria2c.
install-tool-binaries:
    #!/usr/bin/env sh
    set -eu
    if [ "{{ android }}" = true ] && [ "{{ termux }}" = false ]; then
        echo "Android: using CLI tools from PATH"
        exit 0
    fi
    uv run {{ extras }} python -m js.tool_binaries

# Provision managed binaries, using Termux packages on Android.
ensure-tools: install-tool-binaries

# The `browser` extra installs the playwright PYTHON package; the browser
# itself is a separate ~114MB download into ~/.cache/ms-playwright. Without it
# browser_probe fails at runtime with "Executable doesn't exist" even though
# the import succeeds. Idempotent: re-running with the browser present exits
# immediately. Skipped on musl and Termux, where the extra is not installed.
# download the Chromium build browser_probe drives.
install-browser:
    #!/usr/bin/env bash
    set -euo pipefail
    case " {{ extras }} " in
        *" browser "*) ;;
        *) echo "browser extra not installed on this system, skipping the Chromium download"; exit 0 ;;
    esac
    uv run {{ extras }} python -m playwright install chromium

# remove the js launcher and the wiki symlink `just install` made, and a uv
# tool install of js from before the launcher.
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
    for tool in wiki jswarm; do
        link="$(dirname "$launcher")/$tool"
        case "$(readlink "$link" || true)" in
            "$(pwd -P)/tools/$tool"|"$root/current/tools/$tool") rm -f "$link" ;;
        esac
    done

# ── rust (rust/: a Cargo workspace; js runs rust/target/release/js-sessions and js-term) ──
# js-term is ptyd's engine, whose Ghostty VT core builds with Zig 0.15.2 only:
# scripts/ghostty-zig.sh finds it or fetches it once, and these recipes put it
# first on PATH for cargo alone.

# build the release binaries js runs. Needs cargo (https://rustup.rs).
rust-build:
    #!/usr/bin/env bash
    set -euo pipefail
    if ! command -v cargo >/dev/null; then
        echo "!! cargo not found: install Rust (curl https://sh.rustup.rs -sSf | sh), then rerun" >&2
        exit 1
    fi
    PATH="$(scripts/ghostty-zig.sh):$PATH" cargo build --release --locked --manifest-path rust/Cargo.toml

# the Rust tests.
rust-test:
    PATH="$(scripts/ghostty-zig.sh):$PATH" cargo test --release --locked --manifest-path rust/Cargo.toml

# cargo fmt --check, and clippy with warnings as errors.
rust-lint:
    cargo fmt --manifest-path rust/Cargo.toml --all --check
    PATH="$(scripts/ghostty-zig.sh):$PATH" cargo clippy --release --locked --manifest-path rust/Cargo.toml --all-targets -- -D warnings

# ── testing ─────────────────────────────────────────────────────────────────

# the verified offline command from docs/testing-and-development.md.
# skips ai_provider (needs live creds), vision (needs a local vision model),
# and e2e (live end-to-end paths).
# offline suite — skips the live markers. Cached per tree state: an unchanged
# tree replays the last run. `just test --force` reruns.
[positional-arguments]
test *args:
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
    scripts/cached-test.sh "${cache_args[@]}" uv run --extra test pytest -q -m "not ai_provider and not vision and not e2e and not live" -p no:cacheprovider -n logical --dist worksteal "${pytest_args[@]}"

# run the offline suite on another host, from a copy of this checkout. e.g. just test-on vader
[positional-arguments]
test-on host *args:
    scripts/test-on.sh "$@"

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
# wiki agents' deterministic native tools
test-wiki:
    uv run --extra test pytest -q tests/test_wiki_native_tools.py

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
        echo "uv.lock has not changed in $days days (limit $limit): run \`just upgrade\` and \`just tools-upgrade\`, then run the suites and bump the version in pyproject.toml." >&2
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

# move agents from 00-tools.yaml / 00*.md frontmatter to agent.yaml and drop
# tools entries that match no tool, also from existing agent.yaml files. dry
# run unless --apply; --show prints each agent.yaml. default root: the global
# agents dir. just migrate-agents --apply ~/.js/etc/agents .js/etc/agents
[positional-arguments]
migrate-agents *args:
    uv run {{ extras }} python scripts/migrate_agents.py "$@"

# ── build / lockfile / housekeeping ─────────────────────────────────────────

# build sdist + wheel into dist/.
build:
    uv build

# relock deps against the current pyproject (no version upgrades).
lock:
    uv lock

# relock and bump every dep to the latest allowed by pyproject constraints.
upgrade:
    uv lock --upgrade

# show what an upgrade would change, without changing anything.
deps-outdated:
    uv lock --upgrade --dry-run

# report pinned managed binaries that trail their project's latest release.
# exits non-zero when any is stale, so it reads like deps-fresh does.
tools-outdated:
    uv run python scripts/refresh_tool_releases.py --check

# re-pin every managed binary to its latest release: downloads each platform's
# asset, hashes it and the executable inside, and rewrites the pins. Needs gh.
tools-upgrade:
    uv run python scripts/refresh_tool_releases.py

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

# the js benchmark: every mark, or one (--mark tool), one test (--test tool.read
# --target 400), another commit (--commit REV --against REV), a profile
# (--profile lowend). `just jsmark --help` for the rest.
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
