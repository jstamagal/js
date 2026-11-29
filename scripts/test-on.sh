#!/usr/bin/env bash
# Run the offline suite on another host: copy this checkout's files there and
# run pytest in the copy. Usage: scripts/test-on.sh HOST [pytest args...]
# Send remote login banners to stderr so rsync has stdout for its protocol.
set -euo pipefail
host=$1; shift
# Tracked files and new ones not ignored, less the project's own .js/ (its
# local config, which can hold keys). Staging skips tracked files deleted here.
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
git ls-files -co --exclude-standard -z -- . ':!.js' |
    rsync -a --ignore-missing-args --from0 --files-from=- ./ "$stage/"

# Reserve a fresh workspace in either home layout. Each run gets its own
# source and virtual environment, and uv can reuse the host's package cache.
copy=$(ssh "$host" '
    if test -d .js/var; then parent=.js/home; else parent=.js/work; fi
    mkdir -p "$parent" && mktemp -d "$parent/js-test-run.XXXXXXXXXX"
')
# Login shells may print a banner before mktemp's path.
copy=${copy##*$'\n'}
if [[ ! $copy =~ ^\.js/(home|work)/js-test-run\.[[:alnum:]]{10}$ ]]; then
    echo "Unexpected remote workspace path from $host" >&2
    exit 1
fi
rsync -a --exclude=.venv --exclude=__pycache__ "$stage/" "$host:$copy/" || {
    status=$?
    ssh "$host" "rm -rf -- $copy" || :
    exit "$status"
}

args=''
if (( $# )); then args=$(printf ' %q' "$@"); fi
# Most of the host's cores are the suite's: nobody sits at it.
# The remote command takes ownership by rename. On SSH failure the caller
# can remove an unclaimed upload even if the command's status is unknown.
ssh "$host" "workspace=\$PWD/$copy.running
    mv -T -- $copy \"\$workspace\" || exit 1
    trap 'rm -rf -- \"\$workspace\"' EXIT
    cd \"\$workspace\" && PATH=\$HOME/.local/bin:\$PATH JS_TEST_WORKERS=\${JS_TEST_WORKERS:-\$((\$(nproc) - 2))} \
        uv run --extra test --extra browser pytest -q -p no:cacheprovider$args" || {
    status=$?
    ssh "$host" "if test -d $copy && mv -T -- $copy $copy.discard; then rm -rf -- $copy.discard; fi" || :
    exit "$status"
}
