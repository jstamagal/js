#!/usr/bin/env bash
# Builds what js runs of rust/ (js-term, js-sessions) or loads (js-files) and
# puts it in tools/bin, where js finds its other tools. Installed releases and
# linked worktrees share that folder, so each file's name ends in a hash of the
# sources it was built from, and js/rust-build keeps the hash this js goes by.
# Does nothing when they are there. Needs cargo (https://rustup.rs).
set -euo pipefail
cd "$(dirname "$0")/.."
sources="$(find rust \( -name target -o -name '*.md' \) -prune -o -type f -print | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-12)"
parts="js-term:js-term js-sessions:js-sessions js-files:libjs_files.so"
missing=
for part in $parts; do [ -x "tools/bin/${part%%:*}-$sources" ] || missing=yes; done
if [ -n "$missing" ]; then
    if ! command -v cargo >/dev/null; then
        echo "!! cargo not found: install Rust (curl https://sh.rustup.rs -sSf | sh), then rerun" >&2
        exit 1
    fi
    # js-term's Ghostty VT core builds with Zig 0.15.2 only, first on PATH for cargo alone.
    zig="$(scripts/ghostty-zig.sh)"
    PATH="$zig:$PATH" cargo build --release --locked --manifest-path rust/Cargo.toml
    mkdir -p tools/bin
    for part in $parts; do
        # In one step: another build of the same sources may be running from it.
        cp -f "${CARGO_TARGET_DIR:-rust/target}/release/${part#*:}" "tools/bin/.${part%%:*}.$$"
        chmod 755 "tools/bin/.${part%%:*}.$$"
        mv -f "tools/bin/.${part%%:*}.$$" "tools/bin/${part%%:*}-$sources"
    done
fi
[ "$(cat js/rust-build 2>/dev/null)" = "$sources" ] || echo "$sources" > js/rust-build
