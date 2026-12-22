#!/usr/bin/env bash
# Run the offline suite once per command and tree state. The key is HEAD plus
# hashes of the command and working-tree diff (tracked and untracked), so a matching run replays
# the last run — its output, its exit code, who ran it and when — instead of
# spending minutes re-learning the same answer. `just test-all --force` reruns.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"
cache_dir="$(git rev-parse --absolute-git-dir)/js-test-cache"
mkdir -p "$cache_dir"

# What failed, by name, for a red run. A failure can come from where the suite
# runs (no network, inside a jail) as much as from the change under test.
red_note() {
    local failed errors
    failed=$(grep -c '^FAILED' "$hit.out")
    errors=$(grep -c '^ERROR' "$hit.out")
    echo "== RED: $failed failed, $errors errors"
    grep -E '^(FAILED|ERROR) ' "$hit.out" | cut -d' ' -f1-2 | head -20 | sed 's/^/   /'
    echo "== Fix the code, not the test: never delete, skip or weaken one to get green."
}

force=0
if [ "${1:-}" = "--force" ]; then force=1; shift; fi

head=$(git rev-parse HEAD)
dirty=$( { git diff HEAD --no-color; git ls-files --others --exclude-standard -z | xargs -0 -r sha256sum; } | sha256sum | cut -c1-16)
command_key=$(printf '%s\0' "$@" | sha256sum | cut -c1-16)
key="${head:0:12}-${dirty}-${command_key}"
hit="$cache_dir/$key"

if [ $force -eq 0 ] && [ -f "$hit.out" ] && [ -f "$hit.meta" ]; then
    cat "$hit.out"
    echo
    echo "== cached run, tree unchanged: $(cat "$hit.meta")  (just test-all --force reruns)"
    code=$(cat "$hit.code")
    if [ "$code" != 0 ]; then
        red_note
    fi
    exit "$code"
fi

tmp=$(mktemp)
"$@" 2>&1 | tee "$tmp"
code=${PIPESTATUS[0]}
mv "$tmp" "$hit.out"
echo "$code" > "$hit.code"
if [ "$code" != 0 ]; then
    red_note
fi
echo "$(date '+%Y-%m-%d %H:%M') by ${JS_TEST_ACTOR:-${USER:-?}} on $(hostname) at ${head:0:7}$( [ "$dirty" != "$(printf '' | sha256sum | cut -c1-16)" ] && echo '+dirty')" > "$hit.meta"
# keep the last 20 runs
ls -t "$cache_dir"/*.meta 2>/dev/null | tail -n +21 | sed 's/\.meta$//' | xargs -r -I{} rm -f {}.out {}.meta {}.code
exit "$code"
