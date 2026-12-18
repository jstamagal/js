#!/bin/sh
# Print the directory holding Zig 0.15.2, the one Zig that builds Ghostty's
# VT core (rust/term, through the libghostty-vt crate); newer Zig refuses
# Ghostty's build. Uses a zig 0.15.2 on PATH, else the copy in
# $XDG_DATA_HOME/zig (where ptyd's justfile looks too), else downloads the
# release from ziglang.org into it, checked against the sha256 pinned here.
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
