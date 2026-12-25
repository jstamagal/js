#!/bin/sh
# Puts js's Rust programs, js-term and js-sessions, and its library js-files
# into tools/bin, where js finds its other tools.
#   rust-build.sh             in a checkout: from its rust/ as it stands
#   rust-build.sh CHECKOUT    in a release: with the crates CHECKOUT has compiled
#   rust-build.sh --kept      says whether there is nothing to compile, and
#                             downloads what is not kept
#   rust-build.sh --source    prints the SOURCE of its rust/
#
# Releases and linked worktrees share tools/bin, so each file's name ends in
# its SOURCE, and js/rust-build keeps the SOURCE that this js goes by. SOURCE is
# a hash over what the crates are built from, so a README under rust/ compiles
# nothing. The last five stay in ~/.cache/js/rust too, for every checkout.
# A SOURCE that is not kept is downloaded, if .github/workflows/rust-parts.yml
# has built it for this machine. Else cargo compiles it, in the checkout's
# rust/target, which holds the crates that did not change; in the release when
# the checkout's rust/ is not that source. Without cargo js does the work of
# these parts in Python.
set -eu
cd "$(dirname "$0")/.."
here="$(pwd -P)"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/js/rust"
parts="js-term:js-term js-sessions:js-sessions js-files:libjs_files.so" # NAME:what cargo calls it
# A file that a crate reads while it compiles belongs in its src/.
inputs='/src/|\.rs$|/Cargo\.(toml|lock)$|/rust-toolchain|/\.cargo/'
source_in() { # source_in DIR: the SOURCE of its rust/
    { cd "$1" && find rust -name target -prune -o -type f -print | grep -E "$inputs" | LC_ALL=C sort |
        tr '\n' '\0' | xargs -0 sha256sum && echo "${RUSTFLAGS:-}"; } | sha256sum | cut -c1-12
}
source="$(source_in "$here")"
there() { for part in $parts; do [ -x "tools/bin/${part%%:*}-$source" ] || return 1; done; }
case "${1:-}" in
    --source) echo "$source"; exit ;;
    --kept) if there || [ -d "$cache/$source" ]; then exit 0; fi ;;
esac

put() { # put FILE NAME: swapped in whole, because another js may be using it
    cp "$1" "$(dirname "$2")/.${2##*/}.$$" && chmod 755 "$(dirname "$2")/.${2##*/}.$$" &&
        mv -f "$(dirname "$2")/.${2##*/}.$$" "$2"
}
take_kept() {
    if ! there; then
        [ -d "$cache/$source" ] || return 1
        mkdir -p tools/bin
        for part in $parts; do put "$cache/$source/${part%%:*}" "tools/bin/${part%%:*}-$source" || return 1; done
        touch "$cache/$source"
    fi
    if [ "$(cat js/rust-build 2>/dev/null)" != "$source" ]; then
        echo "$source" > "js/.rust-build.$$" && mv -f "js/.rust-build.$$" js/rust-build
    fi
}
new_folder() { rm -rf "$cache"/.new.* && mktemp -d "$cache/.new.XXXXXX"; }
keep() { # keep DIR: as the parts of SOURCE; the five used last stay
    touch "$1" && sync "$1"/* && rm -rf "${cache:?}/$source" && mv "$1" "$cache/$source" &&
        ls -t "$cache" | tail -n +6 | while read -r old; do rm -rf "${cache:?}/$old"; done
}
download() { # says nothing: there is none for a changed rust/, and none without a network
    case "$(uname -m)" in
        x86_64 | amd64) name="$source-x86_64" ;;
        aarch64 | arm64) name="$source-aarch64" ;;
        *) return 1 ;;
    esac
    url="https://github.com/jstamagal/js/releases/download/rust-parts/$name.tar.gz"
    new="$(new_folder)"
    {
        curl -fsSL --connect-timeout 5 --speed-limit 1000 --speed-time 10 -o "$new/tar.gz" "$url" ||
            case $? in 22 | 28) false ;; *) wget -q -T 10 -t 1 -O "$new/tar.gz" "$url" ;; esac # it has none; it stalls
    } 2>/dev/null &&
        tar -xzf "$new/tar.gz" -C "$new" "$name" 2>/dev/null &&
        (cd "$new/$name" && sha256sum -c SHA256SUMS && ./js-term && ./js-sessions stale --home .) >/dev/null 2>&1 </dev/null &&
        [ -s "$new/$name/js-files" ] && keep "$new/$name"
    got=$?
    rm -rf "$new"
    return $got
}
if [ "${1:-}" != --kept ] && take_kept; then exit 0; fi
mkdir -p "$cache"
exec 9<"$cache"
flock 9
# Whoever held the lock may have got the same source.
if [ "${1:-}" = --kept ]; then
    if [ -d "$cache/$source" ] || download; then exit 0; else exit 1; fi
fi
if take_kept || { download && take_kept; }; then exit 0; fi
if ! command -v cargo >/dev/null; then
    rm -f js/rust-build
    echo "js's Rust programs could not be downloaded for this machine, and there is no cargo to compile them, so js does their work in Python. To have them: install Rust (https://rustup.rs), then run just install."
    exit 0
fi
checkout="${1:-$here}"
from="$checkout"
[ "$(source_in "$from")" = "$source" ] || from="$here"
target="$from/rust/target/release"
zig="$(scripts/ghostty-zig.sh)"
# One compiler for each 500 MB of memory: with four of them a 1 GB board (a
# Raspberry Pi 3) kills one or stands still for good. cargo and Zig both start
# as many as there are cores to run on; a jobs limit reaches only cargo.
cores=$(($(sed -n 's/^MemTotal: *\([0-9]*\) kB/\1/p' /proc/meminfo) / 500000))
held=""
if [ "$cores" -lt "$(nproc)" ] && command -v taskset >/dev/null; then
    # the first of those it may run on: a container's need not begin at 0
    held="taskset -c $(sed -n 's/^Cpus_allowed_list:[[:space:]]*//p' /proc/self/status | tr , '\n' |
        while IFS=- read -r first last; do seq "$first" "${last:-$first}"; done | head -n "$((cores > 1 ? cores : 1))" | paste -sd, -)"
fi
build() { PATH="$zig:$PATH" CARGO_TARGET_DIR="$from/rust/target" $held cargo "$@" --release --locked --manifest-path "$from/rust/Cargo.toml" 9<&-; }
# A first build starts from the crates compiled before: a worktree's from the
# main checkout's, a release's from its checkout's. js's own are cleaned out,
# since cargo goes by file times and takes another folder's for current.
# Newer cargos keep it all in build. Each folder is moved in whole.
compiled="$checkout/rust/target/release"
[ "$from" != "$checkout" ] || compiled="$(dirname "$(git -C "$checkout" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)")/rust/target/release"
for part in deps .fingerprint build; do
    if [ -d "$compiled/$part" ] && [ ! -e "$target/$part" ]; then
        mkdir -p "$target/.new-$part"
        cp -a "$compiled/$part/." "$target/.new-$part/"
        mv "$target/.new-$part" "$target/$part"
        build clean --quiet -p js-term -p js-sessions -p js-files
    fi
done
# cargo names each crate that it compiles, and none when all are current.
{ build build 2>&1 || echo failed; } | while IFS= read -r line; do
    case "$line" in
        *" Compiling "*) [ -n "${said:-}" ] || echo "Compiling js's Rust programs. This takes up to a few minutes, and about an hour on a Raspberry Pi 3."; said=1 ;;
        *" Finished "* | *" Downloading "* | *" Downloaded "* | *" Updating "* | *" Blocking "*) ;;
        failed) exit 1 ;;
        *) printf '%s\n' "$line" >&2 ;;
    esac
done
if [ "$(source_in "$from")" != "$source" ]; then
    echo "!! rust/ in $from changed while it was compiled. Run just install again." >&2
    exit 1
fi
new="$(new_folder)"
for part in $parts; do cp "$target/${part#*:}" "$new/${part%%:*}"; done
keep "$new"
[ "$from" = "$checkout" ] || rm -rf "$here/rust/target"
take_kept
