#!/bin/sh
# Why js has a Zig script at all:
#   js's terminal tools (terminal_session, terminal_snapshot) run on ptyd's
#   engine, which is Ghostty's terminal core. js compiles that engine itself
#   as rust/term (the js-term binary), and Ghostty's core only compiles with
#   Zig 0.15.2: the system Zig (0.17.x on yoda) refuses it. js does not use
#   Zig for anything else.
#
# Who runs this: `just rust-build`, `just rust-test`, `just rust-lint` (so
#   `just install`), and tests/conftest.py before the test suite. Each puts
#   the directory this prints at the front of PATH for cargo.
#
# What it does: prints the directory that holds Zig 0.15.2, trying in order
#   1. a zig on PATH that is already 0.15.2;
#   2. the copy in $XDG_DATA_HOME/zig (ptyd's justfile looks there too);
#   3. otherwise downloads that release from ziglang.org into $XDG_DATA_HOME/zig
#      once, checked against the sha256 pinned below.
#
# It can go when js stops building js-term (e.g. if js calls an installed
#   `ptyd` instead), or when Ghostty builds with a current Zig.
set -eu
version=0.15.2
if command -v zig >/dev/null 2>&1 && [ "$(zig version 2>/dev/null)" = "$version" ]; then
    dirname "$(command -v zig)"
    exit 0
fi
case "$(uname -m)" in
    x86_64 | amd64) arch=x86_64 sum=02aa270f183da276e5b5920b1dac44a63f1a49e55050ebde3aecc9eb82f93239 ;;
    aarch64 | arm64) arch=aarch64 sum=958ed7d1e00d0ea76590d27666efbf7a932281b3d7ba0c6b01b0ff26498f667f ;;
    armv7l | armv8l) arch=arm sum=7d8401495065dae45d6249c68d5faf10508f8203c86362ccb698aeaafc66b7cd ;;
    riscv64) arch=riscv64 sum=493512bdca485be3c6a9b0f69dcb4cbe4587f3af8e1be282fdd827108ba39930 ;;
    *)
        echo "!! no Zig $version release is pinned for $(uname -m): put zig $version on PATH and rerun" >&2
        exit 1 ;;
esac
name="zig-$arch-linux-$version"
root="${XDG_DATA_HOME:-$HOME/.local/share}/zig"
if [ -x "$root/$name/zig" ]; then
    echo "$root/$name"
    exit 0
fi
mkdir -p "$root"
tmp="$(mktemp -d "$root/.fetch.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
echo "fetching Zig $version for Ghostty's VT core into $root" >&2
curl -fL --retry 3 -o "$tmp/$name.tar.xz" "https://ziglang.org/download/$version/$name.tar.xz"
echo "$sum  $tmp/$name.tar.xz" | sha256sum -c --quiet - >&2
tar -xJf "$tmp/$name.tar.xz" -C "$tmp"
mv "$tmp/$name" "$root/$name"
echo "$root/$name"
