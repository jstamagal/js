#!/bin/sh
# js bootstrap: from a bare box with curl (or wget) to a working js.
#
#   curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh
#
# Options (after `sh -s --` when piped):
#   --no-sudo   never touch the package manager; everything lands in ~/js/tools
#   --yes       ask nothing; keys come from the environment (TYPESAFE_API_KEY=...)
#   --tools     only (re)install the tools in ~/js/tools, skip js itself
#   --update    refresh every tool to its latest release, then reinstall js
#
# What it does, in order:
#   1. git, a C compiler (clang) and bash from the package manager, through
#      sudo unless --no-sudo. Without root it carries on: git comes from
#      conda-forge through pixi, cc is Zig's clang through `uv tool`.
#   2. eget, then eget installs the latest release of everything else into
#      ~/js/tools/bin: uv just nvim rg fd bat fzf ast-grep aria2c obscura;
#      go and node through `eget sdk`. ~/js/tools/eget is eget's config.
#   3. rustup + cargo (stable), clones js to ~/js, runs `just install`.
#   4. One marked line at the top of ~/.bashrc, ~/.zshrc and ~/.profile
#      sources ~/js/tools/env.sh, which puts all of it on PATH.
#
# Rerunning is safe: it skips what is there. Environment overrides:
# JS_DIR (default ~/js), JS_REPO, JS_BRANCH, GITHUB_TOKEN (eget's API quota).
set -eu

JS_DIR="${JS_DIR:-$HOME/js}"
JS_REPO="${JS_REPO:-https://github.com/jstamagal/js}"
JS_BRANCH="${JS_BRANCH:-main}"
TOOLS="$JS_DIR/tools"
BIN="$TOOLS/bin"
ONELINER="curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh -s --"

use_sudo=1 ask=1 do_js=1 update=0
for arg in "$@"; do
    case "$arg" in
        --no-sudo) use_sudo=0 ;;
        --yes | -y) ask=0 ;;
        --tools) do_js=0 ;;
        --update) update=1 ;;
        -h | --help) sed -n '2,25p' "$0" 2>/dev/null || echo "see the top of install.sh"; exit 0 ;;
        *) echo "!! unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done
# A piped install has no terminal on stdin; keys can still be typed on /dev/tty.
if [ "$ask" = 1 ] && ! { [ -r /dev/tty ] && (: </dev/tty) 2>/dev/null; }; then ask=0; fi

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31m!!\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

mkdir -p "$BIN" "$TOOLS/lib" "$TOOLS/share"
PATH="$BIN:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
export PATH

# ── platform ────────────────────────────────────────────────────────────────
case "$(uname -m)" in
    x86_64 | amd64) arch=amd64 rarch=x86_64 ;;
    aarch64 | arm64) arch=arm64 rarch=aarch64 ;;
    *) die "unsupported CPU $(uname -m): js bootstraps x86_64 and aarch64" ;;
esac
libc=gnu
if ls /lib/ld-musl-* >/dev/null 2>&1 || { have ldd && ldd --version 2>&1 | grep -qi musl; }; then libc=musl; fi
say "platform: linux/$arch, libc $libc"

fetch() { # fetch URL FILE
    if have curl; then curl -fsSL --retry 3 -o "$2" "$1"
    elif have wget; then wget -q -O "$2" "$1"
    else die "need curl or wget to download $1"; fi
}

# ── 1. the package manager: git, cc, bash ───────────────────────────────────
have_cc() { have cc || have gcc || have clang; }
need=""
have git || need="$need git"
have_cc || need="$need cc"
have bash || need="$need bash"

pm_install() { # pm_install SUDO
    s="$1"
    if have apt-get; then
        $s apt-get update -qq
        # shellcheck disable=SC2086
        DEBIAN_FRONTEND=noninteractive $s apt-get install -y -qq git clang libc6-dev bash ca-certificates xz-utils
    elif have dnf; then $s dnf install -y -q git clang glibc-devel bash xz
    elif have yum; then $s yum install -y -q git clang glibc-devel bash xz
    elif have zypper; then $s zypper --non-interactive install git clang glibc-devel bash xz
    elif have pacman; then $s pacman -Sy --noconfirm --needed git clang bash xz
    elif have xbps-install; then
        if [ "$libc" = musl ]; then $s xbps-install -Sy git clang musl-devel bash xz
        else $s xbps-install -Sy git clang glibc-devel bash xz; fi
    elif have apk; then
        if [ -f /etc/chimera-release ] || grep -qi chimera /etc/os-release 2>/dev/null; then
            $s apk add git clang bash xz
        else $s apk add git clang musl-dev bash xz; fi
    elif have emerge; then $s emerge --quiet --noreplace dev-vcs/git app-shells/bash
    elif have slackpkg; then $s slackpkg -batch=on -default_answer=y install git llvm bash
    elif have pkg && [ -n "${TERMUX_VERSION:-}" ]; then
        pkg install -y git clang bash
    else
        warn "no package manager I know; carrying on rootless"; return 1
    fi
}

if [ -n "$need" ]; then
    if [ "$use_sudo" = 0 ]; then
        say "rootless (--no-sudo): skipping the package manager for:$need"
    elif [ "$(id -u)" = 0 ]; then
        say "root: installing$need from the package manager"
        pm_install "" || true
    elif have sudo; then
        say "about to use sudo for:$need (package manager)"
        say "rootless instead? hit ^C now and run:  $ONELINER --no-sudo"
        sleep 1
        if sudo -n true 2>/dev/null || [ "$ask" = 1 ]; then
            pm_install sudo || warn "the package manager failed; carrying on rootless"
        else
            warn "sudo wants a password and there is no terminal to type it; carrying on rootless"
        fi
    else
        warn "no sudo here; carrying on rootless"
    fi
fi

# ── 2. eget, then everything eget can fetch ─────────────────────────────────
if [ ! -x "$BIN/eget" ]; then
    say "eget -> $BIN"
    tmp="$(mktemp -d)"
    fetch "https://github.com/inherelab/eget/releases/latest/download/eget-linux-$arch.tar.gz" "$tmp/eget.tgz"
    tar -xzf "$tmp/eget.tgz" -C "$tmp"
    mv "$tmp/eget-linux-$arch" "$BIN/eget"
    chmod 755 "$BIN/eget"
    rm -rf "$tmp"
fi
EGET_CONFIG_DIR="$TOOLS/eget"
export EGET_CONFIG_DIR
mkdir -p "$EGET_CONFIG_DIR"

# eget.toml is written fresh each run from this platform: musl static builds
# wherever a project ships one (they run on any libc), glibc builds otherwise.
# A project with nothing for this platform is left out and named at the end.
write_eget_config() {
    obscura_ok=0 nvim_ok=0 node_sdk=node
    [ "$libc" = gnu ] && obscura_ok=1 && nvim_ok=1
    [ "$libc" = musl ] && node_sdk=node-musl
    cat > "$EGET_CONFIG_DIR/eget.toml" <<EOF
# Written by js's install.sh on every run; edits here are lost. Change install.sh.
[global]
  target = "$BIN"
  cache_dir = "$TOOLS/cache"
  sdk_target = "$TOOLS/share/sdk"
  batch_concurrency = 0

[api_cache]
  enable = true

[packages.uv]
  repo = "astral-sh/uv"
  asset_filters = ["musl", "SUF:.tar.gz"]
  file = "uv,uvx"
[packages.just]
  repo = "casey/just"
  asset_filters = ["musl", "SUF:.tar.gz"]
  file = "just"
[packages.rg]
  repo = "BurntSushi/ripgrep"
  asset_filters = ["musl", "SUF:.tar.gz"]
  file = "rg"
[packages.fd]
  repo = "sharkdp/fd"
  asset_filters = ["musl", "SUF:.tar.gz"]
  file = "fd"
[packages.bat]
  repo = "sharkdp/bat"
  asset_filters = ["musl", "SUF:.tar.gz"]
  file = "bat"
[packages.fzf]
  repo = "junegunn/fzf"
  asset_filters = ["SUF:.tar.gz"]
  file = "fzf"
[packages.ast-grep]
  repo = "ast-grep/ast-grep"
  # its musl build is dynamic (needs ld-musl), so match this box's libc
  asset_filters = ["linux-$libc", "SUF:.zip"]
  file = "ast-grep"
[packages.aria2c]
  repo = "abcfy2/aria2-static-build"
  asset_filters = ["musl_static", "SUF:.zip"]
  file = "aria2c"
EOF
    if [ "$obscura_ok" = 1 ]; then cat >> "$EGET_CONFIG_DIR/eget.toml" <<EOF
[packages.obscura]
  repo = "h4ckf0r0day/obscura"
  asset_filters = ["SUF:linux-stealth.tar.gz", "^no-render"]
  file = "obscura,obscura-worker"
EOF
    fi
    if [ "$nvim_ok" = 1 ]; then cat >> "$EGET_CONFIG_DIR/eget.toml" <<EOF
[packages.nvim]
  repo = "neovim/neovim"
  asset_filters = ["SUF:.tar.gz"]
  target = "$TOOLS/share/nvim"
  extract_all = true
  strip_components = 1
EOF
    fi
    cat >> "$EGET_CONFIG_DIR/eget.toml" <<EOF

[sdk.go]
  index_url = "https://go.dev/dl/?mode=json"
  index_format = "json"
  index_parser = "go-json"
  url_template = "https://go.dev/dl/go{version}.{os}-{arch}.{ext}"
  filename_pattern = "go{version}.{os}-{arch}.{ext}"
  target = "go/{version}"
  strip_components = 1
  ext_map = { linux = "tar.gz" }
[sdk.node]
  index_url = "https://nodejs.org/dist/index.json"
  index_format = "json"
  index_parser = "node-json"
  url_template = "https://nodejs.org/dist/v{version}/node-v{version}-{os}-{arch}.{ext}"
  filename_pattern = "node-v{version}-{os}-{arch}.{ext}"
  target = "node/{version}"
  strip_components = 1
  arch_map = { amd64 = "x64", arm64 = "arm64" }
  ext_map = { linux = "tar.xz" }
[sdk.node-musl]
  index_url = "https://unofficial-builds.nodejs.org/download/release/index.json"
  index_format = "json"
  index_parser = "node-json"
  url_template = "https://unofficial-builds.nodejs.org/download/release/v{version}/node-v{version}-{os}-{arch}.{ext}"
  filename_pattern = "node-v{version}-{os}-{arch}.{ext}"
  target = "node/{version}"
  strip_components = 1
  arch_map = { amd64 = "x64-musl", arm64 = "arm64-musl" }
  ext_map = { linux = "tar.xz" }
EOF
}
write_eget_config

if [ "$update" = 1 ]; then
    say "eget: updating every tool to its latest release"
    eget update --all --batch 0 </dev/null || warn "eget update reported failures (above)"
else
    say "eget: installing the latest uv just rg fd bat fzf ast-grep aria2c$([ "$obscura_ok" = 1 ] && echo ' obscura')$([ "$nvim_ok" = 1 ] && echo ' nvim')"
    eget install --all --batch 0 --quiet </dev/null || warn "eget install reported failures (above)"
fi

# go and node: eget's SDK store, newest stable, linked into bin.
link_sdk() { # link_sdk SDK NAME... : point bin/NAME at the newest installed SDK
    sdk="$1"; shift
    dir="$(ls -d "$TOOLS/share/sdk/$sdk"/*/ 2>/dev/null | sort -V | tail -1)"
    [ -n "$dir" ] || return 1
    for exe in "$@"; do [ -x "$dir/bin/$exe" ] && ln -sfn "$dir/bin/$exe" "$BIN/$exe"; done
    return 0
}
eget sdk index refresh --all >/dev/null 2>&1 || warn "eget could not refresh the go/node indexes"
if [ "$update" = 1 ] || [ ! -e "$BIN/go" ]; then
    eget sdk install go@latest </dev/null >/dev/null 2>&1 || warn "go: eget sdk install failed"
fi
if [ "$update" = 1 ] || [ ! -e "$BIN/node" ]; then
    eget sdk install "$node_sdk@latest" </dev/null >/dev/null 2>&1 || warn "node: eget sdk install $node_sdk failed"
fi
link_sdk go go gofmt || true
link_sdk node node npm npx corepack || true
[ "$nvim_ok" = 1 ] && [ -x "$TOOLS/share/nvim/bin/nvim" ] && ln -sfn "$TOOLS/share/nvim/bin/nvim" "$BIN/nvim"

# ── git and cc without root ─────────────────────────────────────────────────
if ! have git; then
    if [ "$libc" = gnu ]; then
        say "git from conda-forge through pixi (no root)"
        PIXI_HOME="$TOOLS/share/pixi"
        export PIXI_HOME
        [ -x "$BIN/pixi" ] || eget install --to "$BIN" --asset "musl,SUF:.tar.gz" prefix-dev/pixi </dev/null >/dev/null
        pixi global install git >/dev/null 2>&1 && ln -sfn "$PIXI_HOME/bin/git" "$BIN/git" || warn "pixi could not install git"
    fi
    have git || die "no git and no rootless way to get one on $libc: install git and rerun"
fi

# cc: the system's if there is one, else Zig's clang. cargo wants one program
# named cc, and Rust passes --target=x86_64-unknown-linux-gnu where Zig wants
# x86_64-linux-gnu, so each wrapper rewrites the triple.
if ! have_cc; then
    say "cc: Zig's clang through uv (no root)"
    UV_TOOL_BIN_DIR="$BIN" uv tool install --quiet ziglang >/dev/null
    for t in cc c++ ar ranlib; do
        cat > "$BIN/$t" <<EOF
#!/bin/sh
# js install.sh: $t is Zig's, with Rust target triples rewritten for Zig.
for a; do shift
    case "\$a" in --target=*-unknown-linux-*) a="--target=\$(printf %s "\${a#--target=}" | sed 's/-unknown-/-/')" ;; esac
    set -- "\$@" "\$a"
done
exec python-zig $t "\$@"
EOF
        chmod 755 "$BIN/$t"
    done
fi
if ! have cc && have clang; then ln -sfn "$(command -v clang)" "$BIN/cc"; fi
if ! have c++ && have clang++; then ln -sfn "$(command -v clang++)" "$BIN/c++"; fi

# ── rustup ──────────────────────────────────────────────────────────────────
if ! have cargo; then
    say "rust (stable) through rustup"
    tmp="$(mktemp -d)"
    fetch "https://static.rust-lang.org/rustup/dist/$rarch-unknown-linux-$libc/rustup-init" "$tmp/rustup-init"
    chmod 755 "$tmp/rustup-init"
    "$tmp/rustup-init" -y -q --no-modify-path --default-toolchain stable --profile minimal >/dev/null
    rm -rf "$tmp"
elif [ "$update" = 1 ] && have rustup; then
    rustup update >/dev/null 2>&1 || warn "rustup update failed"
fi

# ── the shell environment ───────────────────────────────────────────────────
cat > "$TOOLS/env.sh" <<EOF
# Written by js's install.sh: js's tools on PATH. Sourced from the top of your
# shell rc files so non-interactive shells get it too.
case ":\$PATH:" in *":$BIN:"*) ;; *) PATH="$BIN:\$HOME/.local/bin:\$HOME/.cargo/bin:\$PATH" ;; esac
case ":\${LD_LIBRARY_PATH:-}:" in *":$TOOLS/lib:"*) ;; *) LD_LIBRARY_PATH="$TOOLS/lib\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}" ;; esac
EGET_CONFIG_DIR="$EGET_CONFIG_DIR"
COLORTERM="\${COLORTERM:-truecolor}"
export PATH LD_LIBRARY_PATH EGET_CONFIG_DIR COLORTERM
EOF
line="[ -f \"$TOOLS/env.sh\" ] && . \"$TOOLS/env.sh\" # js tools"
for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
    case "$rc" in */.zshrc) [ -f "$rc" ] || have zsh || continue ;; esac
    [ -f "$rc" ] || : > "$rc"
    grep -qF "# js tools" "$rc" 2>/dev/null && continue
    # First line, ahead of any "return if not interactive" guard.
    { echo "$line"; cat "$rc"; } > "$rc.js-tmp" && mv "$rc.js-tmp" "$rc"
    say "added the js tools line to the top of $rc"
done
. "$TOOLS/env.sh"

# ── 3. js itself ────────────────────────────────────────────────────────────
if [ "$do_js" = 1 ]; then
    if [ ! -d "$JS_DIR/.git" ]; then
        say "js: cloning $JS_REPO ($JS_BRANCH) into $JS_DIR"
        # init + fetch, not clone: $JS_DIR already holds tools/, which git ignores.
        git -C "$JS_DIR" init -q
        git -C "$JS_DIR" remote add origin "$JS_REPO"
        git -C "$JS_DIR" fetch -q origin "$JS_BRANCH"
        git -C "$JS_DIR" checkout -q -B "$JS_BRANCH" FETCH_HEAD
        git -C "$JS_DIR" branch -q -u "origin/$JS_BRANCH" 2>/dev/null || true
    elif [ "$update" = 1 ]; then
        git -C "$JS_DIR" pull -q --ff-only || warn "js: git pull did not fast-forward; installing what is checked out"
    fi
    cd "$JS_DIR"
    if [ "$ask" = 1 ]; then just install </dev/tty; else JS_INSTALL_YES=1 just install </dev/null; fi
fi

# ── report ──────────────────────────────────────────────────────────────────
say "tools in $BIN:"
missing=""
for t in git cc cargo uv just nvim go node rg fd bat fzf ast-grep aria2c obscura eget js; do
    if have "$t"; then printf '   %-9s %s\n' "$t" "$(command -v "$t")"; else missing="$missing $t"; fi
done
[ -z "$missing" ] || warn "not installed:$missing$([ "$libc" = musl ] && echo " (no musl release upstream; use your package manager)")"
say "open a new shell, or run:  . $TOOLS/env.sh"
say "later: $ONELINER --update   refreshes every tool to its latest release"
