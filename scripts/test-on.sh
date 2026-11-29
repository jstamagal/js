#!/usr/bin/env bash
# Run the offline suite on another host: copy this checkout's files there and
# run pytest in the copy. Usage: scripts/test-on.sh HOST [pytest args...]
set -euo pipefail
host=$1; shift
# In the host's js home: under home/ when the home has the layout with var/,
# else under work/ as a home of the layout before it keeps its workspaces.
if ssh "$host" test -d .js/var; then
    copy=.js/home/js-test-$(basename "$PWD")
else
    copy=.js/work/js-test-$(basename "$PWD")
fi
# Tracked files and new ones not ignored, less the project's own .js/ (its
# local config, which can hold keys); a tracked file deleted here is skipped.
# They go by way of a staged copy, so a file gone from the checkout is
# deleted on the host too.
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
git ls-files -co --exclude-standard -z -- . ':!.js' |
    rsync -a --ignore-missing-args --from0 --files-from=- ./ "$stage/"
rsync -a --delete --exclude=.venv --exclude=__pycache__ "$stage/" "$host:$copy/"
args=$(printf ' %q' "$@")
# Most of the host's cores are the suite's: nobody sits at it.
ssh "$host" "cd $copy && PATH=\$HOME/.local/bin:\$PATH JS_TEST_WORKERS=\${JS_TEST_WORKERS:-\$((\$(nproc) - 2))} \
    uv run --extra test --extra browser pytest -q -p no:cacheprovider$args"
