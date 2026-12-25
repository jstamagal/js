#!/bin/sh
# Puts js-term and js-sessions into rust/target/release beside this script.
#   rust-build.sh                    in a checkout: from its rust/ as it stands
#   rust-build.sh CHECKOUT COMMIT    in a release, COMMIT's files without .git
#   rust-build.sh --kept             only says whether HEAD's are kept
#
# The binaries of a committed source are kept in ~/.cache/js/rust/SOURCE, and
# every checkout and release takes them from there. SOURCE is a hash over what
# the crates are built from, so a README under rust/ compiles nothing. cargo
# runs for a SOURCE that is not kept, in the checkout's rust/target, which
# holds the crates that did not change; in the release when the checkout's
# rust/ is not that source.
set -eu
cd "$(dirname "$0")/.."
here="$(pwd -P)"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/js/rust"
# A file that a crate reads while it compiles belongs in its src/.
inputs='/src/|\.rs$|/Cargo\.(toml|lock)$|/rust-toolchain|/\.cargo/'
source_at() { # source_at COMMIT: its SOURCE, or nothing without git
    files="$(git -C "$checkout" ls-tree -r "$1" -- rust)" && [ -n "$files" ] || return 0
    { echo "$files" | grep -E "$inputs"; echo "${RUSTFLAGS:-}"; } | git hash-object --stdin
}
checkout="$here" commit=HEAD
case "${1:-}" in "" | --kept) ;; *) checkout="$1" commit="$2" ;; esac
source="$(source_at "$commit")"
if [ "${1:-}" = --kept ]; then [ -n "$source" ] && [ -d "$cache/$source" ]; exit; fi

is_source() { # whether the checkout's rust/ is SOURCE, with no change on top
    [ -n "$source" ] && [ "$(source_at HEAD)" = "$source" ] &&
        ! git -C "$checkout" status --porcelain -uall -- rust | grep -qE "$inputs"
}
take() { # take DIR: its two binaries, each swapped in whole because one may be running
    mkdir -p rust/target/release || return 1
    for name in js-term js-sessions; do
        cp "$1/$name" "rust/target/release/.$name.$$" &&
            mv -f "rust/target/release/.$name.$$" "rust/target/release/$name" || return 1
    done
}
take_kept() { [ -n "$source" ] && [ -d "$cache/$source" ] && take "$cache/$source" && touch "$cache/$source"; }

from="$checkout"
if ! is_source; then
    from="$here"
    [ "$checkout" != "$here" ] || source="" # uncommitted: cargo's alone, and not kept
fi
if take_kept; then exit 0; fi
mkdir -p "$cache"
exec 9<"$cache"
flock 9
# Whoever held the lock may have built the same source.
if take_kept; then exit 0; fi
if ! command -v cargo >/dev/null; then
    echo "!! js's Rust programs cannot be compiled without cargo. Install Rust with: curl https://sh.rustup.rs -sSf | sh" >&2
    exit 1
fi
target="$from/rust/target/release"
zig="$(scripts/ghostty-zig.sh)"
# One compiler for each 500 MB of memory: with four of them a 1 GB board (a
# Raspberry Pi 3) kills one or stands still for good. cargo and Zig both start
# as many as there are cores to run on; a jobs limit reaches only cargo.
cores=$(($(sed -n 's/^MemTotal: *\([0-9]*\) kB/\1/p' /proc/meminfo) / 500000))
held=""
if [ "$cores" -lt "$(nproc)" ] && command -v taskset >/dev/null; then held="taskset -c 0-$((cores > 1 ? cores - 1 : 0))"; fi
build() { PATH="$zig:$PATH" CARGO_TARGET_DIR="$from/rust/target" $held cargo "$@" --release --locked --manifest-path "$from/rust/Cargo.toml" 9<&-; }
# A first build starts from the crates compiled before: a worktree's from the
# main checkout's, a release's from its checkout's. js's own two are cleaned
# out, since cargo goes by file times and takes another folder's for current.
# Newer cargos keep it all in build. Each folder is moved in whole.
compiled="$checkout/rust/target/release"
[ "$from" != "$checkout" ] || compiled="$(dirname "$(git -C "$checkout" rev-parse --path-format=absolute --git-common-dir)")/rust/target/release"
for part in deps .fingerprint build; do
    if [ -d "$compiled/$part" ] && [ ! -e "$target/$part" ]; then
        mkdir -p "$target/.new-$part"
        cp -a "$compiled/$part/." "$target/.new-$part/"
        mv "$target/.new-$part" "$target/$part"
        build clean --quiet -p js-term -p js-sessions
    fi
done
# cargo names each crate that it compiles, and none when the binaries are current.
{ build build 2>&1 || echo failed; } | while IFS= read -r line; do
    case "$line" in
        *" Compiling "*) [ -n "${said:-}" ] || echo "Compiling js's Rust programs. This can take a few minutes."; said=1 ;;
        *" Finished "* | *" Downloading "* | *" Downloaded "* | *" Updating "* | *" Blocking "*) ;;
        failed) exit 1 ;;
        *) printf '%s\n' "$line" >&2 ;;
    esac
done
if [ "$from" = "$checkout" ] && ! is_source; then
    [ "$checkout" != "$here" ] || exit 0
    echo "!! rust/ in $checkout changed while it was compiled. Run just install again." >&2
    exit 1
fi
if [ "$from" != "$here" ]; then take "$target"
elif [ "$from" != "$checkout" ]; then rm -rf "$target/deps" "$target/.fingerprint" "$target/build"; fi
rm -rf "$cache"/.new.*
new="$(mktemp -d "$cache/.new.XXXXXX")"
cp "$target/js-term" "$target/js-sessions" "$new"
sync "$new/js-term" "$new/js-sessions"
rm -rf "${cache:?}/$source"
mv "$new" "$cache/$source"
# The five used last stay.
ls -t "$cache" | tail -n +6 | while read -r old; do rm -rf "${cache:?}/$old"; done
