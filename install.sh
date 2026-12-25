#!/bin/sh
# js installer: from a bare box with curl (or wget) to a working js, and the
# same script behind `just install` in a checkout.
#
#   curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh -s -- --full --yes
#   just install [--full] [--update] [--no-sudo] [--yes]
#
#   --full      also the nice-to-haves agents reach for (defaults/etc/tools/full);
#               a box that had --full keeps it on later runs
#   --no-sudo   never touch the package manager; everything is rootless
#   --yes       ask nothing; API keys come from the environment and are saved
#               (TYPESAFE_API_KEY=... SERPER_API_KEY=... sh -s -- --yes)
#   --update    every tool to its latest release, rustup update, git pull
#   --tools     only the tools in ~/js/tools, not js itself or the hooks
#
# What it does:
#   1. git, a C compiler and bash from the package manager, through sudo unless
#      --no-sudo (^C in the one second it waits to go rootless). Without root:
#      git from conda-forge through pixi, cc as Zig's clang through `uv tool`.
#   2. eget, then every tool listed in defaults/etc/tools/base (and full), each the
#      latest release, into ~/js/tools/bin. defaults/etc/tools/README.md says how to
#      add one.
#   3. js: clone to ~/js (or use this checkout), download its Rust programs, or
#      compile them where there is no download (rustup + cargo into ~/.cargo;
#      without either js does their work in Python), put `js` on PATH,
#      run each tool's install hook (MCP servers, skills), write js's Tab
#      completion for bash, zsh and fish.
#   4. One line at the top of ~/.bashrc, ~/.zshrc and ~/.profile sources
#      ~/js/tools/env.sh, which puts all of it on PATH.
#
# Rerunning is safe and quick: what is there stays. Environment: JS_DIR
# (default ~/js), JS_REPO, JS_BRANCH, JS_HOME (~/.js), GITHUB_TOKEN (eget's
# GitHub API quota; gh's login works too).
set -eu

JS_REPO="${JS_REPO:-https://github.com/jstamagal/js}"
JS_BRANCH="${JS_BRANCH:-main}"
JS_HOME="${JS_HOME:-$HOME/.js}"
ONELINER="curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh -s --"
# Run from a checkout (`just install`, ./install.sh): install that checkout.
here=""
case "$0" in */install.sh | install.sh) here="$(cd "$(dirname "$0")" && pwd -P)" ;; esac
if [ -n "$here" ] && [ -f "$here/justfile" ] && [ -d "$here/defaults/etc/tools" ]; then
    JS_DIR="$here"
else
    JS_DIR="${JS_DIR:-$HOME/js}"
fi
again="just install"
[ "$(pwd -P)" = "$here" ] || again="sh $JS_DIR/install.sh"
TOOLS="$JS_DIR/tools"
BIN="$TOOLS/bin"

use_sudo=1 ask=1 do_js=1 update=0 full=0
for arg in "$@"; do
    case "$arg" in
        --full) full=1 ;;
        --no-sudo) use_sudo=0 ;;
        --yes | -y) ask=0 ;;
        --update) update=1 ;;
        --tools) do_js=0 ;;
        -h | --help) sed -n '2,34p' "${here:+$here/install.sh}" 2>/dev/null || echo "options: --full --no-sudo --yes --update --tools"; exit 0 ;;
        *) echo "!! unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done
# Piped from curl, stdin is the script; questions go to the terminal instead.
if [ "$ask" = 1 ] && ! { [ -r /dev/tty ] && (: </dev/tty) 2>/dev/null; }; then ask=0; fi

say() { printf '%s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31m!!\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

mkdir -p "$BIN" "$TOOLS/lib" "$TOOLS/share" "$TOOLS/eget"
terminal_path="$PATH"
PATH="$BIN:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
export PATH

# ── platform ────────────────────────────────────────────────────────────────
case "$(uname -m)" in
    x86_64 | amd64) arch=amd64 rarch=x86_64 ;;
    aarch64 | arm64) arch=arm64 rarch=aarch64 ;;
    *) die "js installs on x86_64 and aarch64 computers only, and this one is $(uname -m)." ;;
esac
libc=gnu
if ls /lib/ld-musl-* >/dev/null 2>&1 || { have ldd && ldd --version 2>&1 | grep -qi musl; }; then libc=musl; fi
if have flock; then # one install at a time in a checkout
    exec 8<"$TOOLS"
    flock -n 8 || { say "Another install of js is running. This one goes on when it is done."; flock 8; }
fi
# An install that stops half way says which js runs now.
launcher="${JS_LAUNCHER:-$HOME/.local/bin/js}"
current="${JS_RELEASE_ROOT:-$HOME/.local/share/js}/current"
before="$(readlink "$current" || true)"
stopped() {
    [ $? != 0 ] && [ "$do_js" = 1 ] && [ -e "$launcher" ] && [ "$before" = "$(readlink "$current")" ] || return 0
    if grep -qF -- "--project \"$JS_DIR\"" "$launcher"; then
        # A launcher from before releases runs the checkout itself. The way back is the last commit here from before them.
        old="$(git -C "$JS_DIR" reflog --format=%h | while read -r c; do
            git -C "$JS_DIR" cat-file -e "$c:scripts/prune-releases.py" 2>/dev/null || { echo "$c"; break; }; done)"
        warn "The install stopped, and js runs from $JS_DIR as it is now. To go on: $again.${old:+ To go back: git -C $JS_DIR reset --keep $old}"
    else
        warn "The install stopped, and js is still the one you had. To go on: $again"
    fi
}
trap stopped EXIT
trap 'exit 130' INT TERM # dash runs no EXIT trap on a signal

if [ "$update" = 1 ]; then say "Updating. This can take a few minutes."
elif [ ! -f "$TOOLS/env.sh" ]; then say "Installing into $JS_DIR. The first time takes a few minutes."; fi
# js builds small things with the C compiler: a first install brings one.
want_cc=1
if [ -f "$TOOLS/env.sh" ]; then want_cc=0; fi

fetch() { # fetch URL FILE: curl, else wget (a box's curl can be broken)
    have curl || have wget || die "need curl or wget to download $1"
    if have curl && curl -fsSL --connect-timeout 15 --retry 3 -o "$2" "$1" 2>/dev/null; then return 0; fi
    have wget && wget -q -T 15 -t 3 -O "$2" "$1"
}

# ── 1. the package manager: git, cc, bash, tar, headers ─────────────────────
# sbin is where root's tools live (slackpkg, xbps-install on some images).
PATH="$PATH:/usr/sbin:/sbin"
# A compiler or ar that is there but cannot run (a missing library) counts as
# missing. The Zig stand-ins this script made earlier do not count.
# (Each check runs in its own sh: `PATH=x some_function` would keep PATH=x
# after the call in bash's sh mode.)
sys_path="$(printf %s "$PATH" | tr ':' '\n' | grep -vx "$BIN" | paste -sd: -)"
sys_works() { PATH="$sys_path" sh -c "$1" >/dev/null 2>&1; }
have_cc() { sys_works 'cc --version || gcc --version || clang --version'; }
need=""
have git || need="$need git"
have bash || need="$need bash"
have tar || need="$need tar"
[ "$want_cc" = 0 ] || have_cc || need="$need cc"
# Downloads need a working TLS: a minimal image can lack CA certificates, or
# ship a curl missing its libraries (Slackware's container).
tls_ok() {
    curl -fsS --connect-timeout 15 -o /dev/null https://github.com 2>/dev/null || wget -q -T 15 -t 1 -O /dev/null https://github.com 2>/dev/null
}
# A box that has js's tools passed this once, and may have nothing to download.
if [ "$update" = 0 ] && [ -f "$TOOLS/env.sh" ]; then tls_ok() { :; }; fi
tls_ok || need="$need tls"

pm_id() {
    for pm in apt-get:apt dnf:dnf yum:dnf zypper:zypper pacman:pacman xbps-install:xbps apk:apk emerge:emerge slackpkg:slackpkg; do
        if have "${pm%%:*}"; then echo "${pm#*:}"; return; fi
    done
    if have pkg && [ -n "${TERMUX_VERSION:-}" ]; then echo pkg; fi
}
pm="$(pm_id)"
chimera=0; grep -qi chimera /etc/os-release 2>/dev/null && chimera=1
pkgs() { # the packages that give what $need names, for $pm
    out=""
    for n in $need; do
        case "$n:$pm" in
            cc:apt) out="$out clang libc6-dev" ;;
            cc:dnf | cc:zypper) out="$out clang glibc-devel" ;;
            cc:xbps) out="$out clang $([ "$libc" = musl ] && echo musl-devel || echo glibc-devel)" ;;
            cc:apk) out="$out $(if [ "$chimera" = 1 ]; then echo base-devel cmd:cc; elif [ "$libc" = gnu ]; then echo clang glibc-dev; else echo clang musl-dev; fi)" ;;
            # slackpkg resolves no dependencies: gcc's own, named.
            cc:slackpkg) out="$out gcc gcc-g++ binutils flex libmpc mpfr gmp isl zstd" ;;
            ar:emerge) out="$out sys-devel/binutils" ;;
            ar:apk) out="$out $([ "$chimera" = 1 ] && echo cmd:ar || echo binutils)" ;;
            ar:slackpkg) out="$out binutils flex" ;;
            ar:*) out="$out binutils" ;;
            cargo:*) out="$out rust cargo" ;;
            cc:emerge) ;; # a stage3 has gcc
            cc:*) out="$out clang" ;;
            kheaders:apt) out="$out linux-libc-dev" ;;
            kheaders:dnf) out="$out kernel-headers" ;;
            kheaders:zypper) out="$out linux-glibc-devel" ;;
            kheaders:pacman) out="$out linux-api-headers" ;;
            kheaders:xbps) out="$out kernel-libc-headers" ;;
            kheaders:apk) out="$out linux-headers" ;;
            kheaders:emerge) out="$out sys-kernel/linux-headers" ;;
            kheaders:slackpkg) out="$out kernel-headers" ;;
            libgcc:apk) out="$out $([ "$chimera" = 1 ] && echo libgcc-chimera libgcc-chimera-devel || echo libgcc)" ;;
            tls:slackpkg) out="$out perl ca-certificates curl brotli cyrus-sasl nghttp2 nghttp3 ngtcp2 libssh2 libpsl" ;;
            tls:emerge) out="$out app-misc/ca-certificates net-misc/curl" ;;
            tls:*) out="$out ca-certificates curl" ;;
            libgcc:*) out="$out libgcc" ;;
            git:emerge) out="$out dev-vcs/git" ;;
            xz:apt) out="$out xz-utils" ;;
            xz:emerge) out="$out app-arch/xz-utils" ;;
            *) out="$out $n" ;;
        esac
    done
    echo "${out# }"
}
pm_run() { # pm_run PACKAGE...: install them with $pm through $pm_s
    s="$pm_s"
    case "$pm" in
        apt) $s apt-get update -qq && DEBIAN_FRONTEND=noninteractive $s apt-get install -y -qq "$@" ;;
        dnf) if have dnf; then $s dnf install -y -q "$@"; else $s yum install -y -q "$@"; fi ;;
        zypper) $s zypper --non-interactive install "$@" ;;
        pacman) $s pacman -Sy --noconfirm --needed "$@" ;;
        xbps) $s xbps-install -Sy "$@" ;;
        apk) $s apk add "$@" ;;
        emerge) $s emerge --quiet --noreplace "$@" ;;
        slackpkg) $s slackpkg -batch=on -default_answer=y update && $s slackpkg -batch=on -default_answer=y install "$@" ;;
        pkg) pkg install -y "$@" ;;
        *) return 1 ;;
    esac
}
pm_s=unset
pm_ok() { # whether the package manager may be used; asks for sudo once
    [ "$pm_s" = unset ] || { [ "$pm_s" != none ]; return; }
    pm_s=none
    if [ "$use_sudo" = 0 ] || [ -z "$pm" ]; then return 1; fi
    if [ "$(id -u)" = 0 ] || [ "$pm" = pkg ]; then pm_s=""; return 0; fi
    have sudo || return 1
    say "Installing these packages with $pm through sudo: $*"
    say "To do without root, press Ctrl-C now and run: $([ -n "$here" ] && echo "$again" || echo "$ONELINER") --no-sudo"
    sleep 1
    if sudo -n true 2>/dev/null || [ "$ask" = 1 ]; then pm_s=sudo; return 0; fi
    warn "sudo wants a password, and there is no terminal to type it in."
    return 1
}

get_needed() {
    [ -n "$need" ] || return 0
    # shellcheck disable=SC2046
    if ! { pm_ok "$(pkgs)" && pm_run $(pkgs); }; then
        warn "These packages are not installed: $(pkgs). If the install fails, install them as root and run it again."
    else
        # --fresh: a CA package set up before perl (Slackware) left the store empty.
        if have update-ca-certificates; then $pm_s update-ca-certificates --fresh >/dev/null 2>&1 || true; fi
    fi
}
get_needed
tls_ok || die "https://github.com cannot be reached. Check the network, the CA certificates and curl, and run this again."

# ── 2. eget, git, the checkout ──────────────────────────────────────────────
have tar || die "Unpacking the downloads needs tar. Install it and run this again."
eget_works() { "$BIN/eget" --version >/dev/null 2>&1; }
if ! eget_works; then
    tmp="$(mktemp -d)"
    # The fork's release first: static builds. Upstream's link glibc >= 2.34.
    for repo in jstamagal/eget inherelab/eget; do
        if fetch "https://github.com/$repo/releases/latest/download/eget-linux-$arch.tar.gz" "$tmp/eget.tgz" 2>/dev/null &&
            tar -xzf "$tmp/eget.tgz" -C "$tmp" && mv "$tmp/eget-linux-$arch" "$BIN/eget" && chmod 755 "$BIN/eget" &&
            eget_works; then break; fi
        rm -f "$BIN/eget"
    done
    if ! eget_works; then
        # Neither runs here (musl, old glibc): build it static with a Go that
        # lives only as long as this step.
        gover="$(fetch "https://go.dev/VERSION?m=text" /dev/stdout | head -1)"
        fetch "https://go.dev/dl/$gover.linux-$arch.tar.gz" "$tmp/go.tgz"
        tar -xzf "$tmp/go.tgz" -C "$tmp"
        CGO_ENABLED=0 GOBIN="$BIN" GOPATH="$tmp/gopath" GOCACHE="$tmp/cache" GOFLAGS=-modcacherw \
            "$tmp/go/bin/go" install github.com/inherelab/eget/cmd/eget@latest
        eget_works || die "eget, which downloads js's tools, does not run here and could not be built."
    fi
    rm -rf "$tmp"
elif [ "$update" = 1 ]; then
    eget update --self >/dev/null 2>&1 </dev/null || warn "eget, which downloads js's tools, could not be updated. To see why: $BIN/eget update --self"
fi
EGET_CONFIG_DIR="$TOOLS/eget"
export EGET_CONFIG_DIR

if ! have git; then
    [ "$libc" = gnu ] || die "js needs git. Install it as root and run this again."
    PIXI_HOME="$TOOLS/share/pixi"
    export PIXI_HOME
    [ -x "$BIN/pixi" ] || eget install --to "$BIN" --asset "musl,SUF:.tar.gz" prefix-dev/pixi </dev/null >/dev/null
    pixi global install git >/dev/null 2>&1 && ln -sfn "$PIXI_HOME/bin/git" "$BIN/git"
    have git || die "js needs git, and it could not be downloaded. Install it as root and run this again."
fi

if [ ! -d "$JS_DIR/.git" ]; then
    # init + fetch, not clone: $JS_DIR already holds tools/, which git ignores.
    git -C "$JS_DIR" init -q
    git -C "$JS_DIR" remote add origin "$JS_REPO"
    git -C "$JS_DIR" fetch -q origin "$JS_BRANCH"
    git -C "$JS_DIR" checkout -q -B "$JS_BRANCH" FETCH_HEAD
    git -C "$JS_DIR" branch -q --set-upstream-to="origin/$JS_BRANCH" 2>/dev/null || true
elif [ "$update" = 1 ] || [ ! -d "$JS_DIR/defaults/etc/tools" ]; then
    # --update, or a checkout from before the tool list: bring it up to date.
    git -C "$JS_DIR" pull -q --ff-only || warn "git pull failed, so the js that is in $JS_DIR now gets installed. To see why: git -C $JS_DIR pull --ff-only"
fi
[ -d "$JS_DIR/defaults/etc/tools/base" ] || die "$JS_DIR is not a js checkout. Move it away and run this again."

# js's Rust programs: kept or downloaded, else there has to be a compiler.
compile=0
"$JS_DIR/scripts/rust-build.sh" --kept || compile=1
if [ "$compile" = 1 ]; then
    need="" want_cc=1
    have_cc || need="$need cc"
    sys_works 'ar --version' || need="$need ar"
    # Zig, which js-term's build fetches, ships as .tar.xz.
    have xz || need="$need xz"
    # js-term's build (Ghostty's VT core, through Zig) includes <linux/futex.h>.
    [ -e /usr/include/linux/futex.h ] || need="$need kheaders"
    # rustup's musl toolchain links libgcc_s, which Chimera does not ship.
    if [ "$libc" = musl ] && ! ls /lib/libgcc_s.so /usr/lib/libgcc_s.so >/dev/null 2>&1; then need="$need libgcc"; fi
    # Chimera: rustup's musl toolchain brings its own crt, which collides with
    # Chimera's (duplicate _start_c); its own rust is built for its toolchain.
    if [ "$chimera" = 1 ] && ! have cargo; then need="$need cargo"; fi
    get_needed
fi

# ── 3. the tool list → eget ─────────────────────────────────────────────────
[ "$full" = 1 ] && : > "$TOOLS/eget/full"
tiers=base
[ -f "$TOOLS/eget/full" ] && tiers="base full"

# NAME.toml / NAME.sh / NAME.off in defaults/etc/tools/TIER, each replaced by the
# same name in $JS_HOME/etc/tools/TIER.
pick() { # pick TIER NAME EXT -> the file to use, or nothing
    if [ -e "$JS_HOME/etc/tools/$1/$2.$3" ]; then echo "$JS_HOME/etc/tools/$1/$2.$3"
    elif [ -e "$JS_DIR/defaults/etc/tools/$1/$2.$3" ]; then echo "$JS_DIR/defaults/etc/tools/$1/$2.$3"; fi
}
# The file with this platform's #@TAG lines switched on and @VARS@ filled in.
render() {
    sed -e "s|^#@$libc ||" -e "s|^#@$arch ||" \
        -e "s|@LIBC@|$libc|g" -e "s|@ARCH@|$arch|g" -e "s|@TOOLS@|$TOOLS|g" -e "s|@BIN@|$BIN|g" "$1"
}
fits() { # fits RENDERED: its `#js: needs` (if any) names this platform
    needs="$(sed -n 's/^#js: needs //p' "$1")"
    [ -z "$needs" ] && return 0
    for n in $needs; do case "$n" in "$libc" | "$arch" | "$libc/$arch") return 0 ;; esac; done
    return 1
}

state="$TOOLS/eget/.run"
rm -rf "$state"; mkdir -p "$state"
: > "$state/links"; : > "$state/sdks"; : > "$state/hooks"; : > "$state/names"; : > "$state/skipped"; : > "$state/pkgs"
cat > "$EGET_CONFIG_DIR/eget.toml" <<EOF
# Written by js's install.sh from defaults/etc/tools on every run; edits here are
# lost. Add a tool there or in $JS_HOME/etc/tools (see defaults/etc/tools/README.md).
[global]
  target = "$BIN"
  cache_dir = "$TOOLS/cache"
  sdk_target = "$TOOLS/share/sdk"
  batch_concurrency = 0

[api_cache]
  enable = true

EOF
for tier in $tiers; do
    names="$(for d in "$JS_DIR/defaults/etc/tools/$tier" "$JS_HOME/etc/tools/$tier"; do
        [ -d "$d" ] && ls "$d"; done | sed -En 's/\.(toml|sh|off)$//p' | sort -u)"
    for name in $names; do
        [ -n "$(pick "$tier" "$name" off)" ] && continue
        toml="$(pick "$tier" "$name" toml)" hook="$(pick "$tier" "$name" sh)"
        for f in $toml $hook; do render "$f" > "$state/$name.$(basename "$f" | sed 's/.*\.//')"; done
        if [ -n "$toml" ]; then
            if ! fits "$state/$name.toml"; then
                # No release for this platform: its distro package, if it names one.
                pk="$(sed -n 's/^#js: pkg //p' "$state/$name.toml")"
                if [ -n "$pk" ] && [ "$update" = 0 ] && have "$name"; then echo "$name" >> "$state/names"
                elif [ -n "$pk" ]; then echo "$name $pk" >> "$state/pkgs"; else echo "$name" >> "$state/skipped"; fi
                continue
            fi
            { cat "$state/$name.toml"; echo; } >> "$EGET_CONFIG_DIR/eget.toml"
            sed -n 's/^#js: link //p' "$state/$name.toml" | tr ' ' '\n' | sed '/^$/d' >> "$state/links"
            sed -n 's/^#js: sdk //p' "$state/$name.toml" >> "$state/sdks"
        fi
        if [ -n "$hook" ]; then echo "$name $hook" >> "$state/hooks"; fi
        echo "$name" >> "$state/names"
    done
done

if [ -s "$state/pkgs" ]; then
    if pm_ok "$(cut -d' ' -f2- "$state/pkgs" | tr '\n' ' ')"; then
        # shellcheck disable=SC2046
        pm_run $(cut -d' ' -f2- "$state/pkgs") || warn "$pm could not install: $(cut -d' ' -f2- "$state/pkgs" | tr '\n' ' ')"
        cut -d' ' -f1 "$state/pkgs" >> "$state/names"
    else
        cut -d' ' -f1 "$state/pkgs" >> "$state/skipped"
    fi
fi

if [ "$update" = 1 ]; then
    eget update --all --batch 0 </dev/null >"$state/eget.log" 2>&1 || { tail -5 "$state/eget.log" >&2; warn "Not every tool in $BIN could be updated (see above). To try again: $again --update"; }
    lacking=--all
else
    # Only what eget has not installed yet is asked for: GitHub answers 60 such
    # requests an hour to one address.
    lacking="$(sed -n 's/^\[packages\.\(.*\)\]$/\1/p' "$EGET_CONFIG_DIR/eget.toml" | while read -r name; do
        { [ -x "$BIN/$name" ] && grep -qsF "[installed.$name]" "$EGET_CONFIG_DIR/installed.toml"; } || printf '%s ' "$name"; done)"
fi
if [ -n "$lacking" ]; then
    # shellcheck disable=SC2086
    eget install --batch 0 --quiet $lacking </dev/null >"$state/eget.log" 2>&1 ||
        { grep -i 'error' "$state/eget.log" >&2 || tail -5 "$state/eget.log" >&2; warn "Not every tool in $BIN could be downloaded (see above). To try again: $again"; }
fi

while read -r rel; do
    if [ -e "$TOOLS/$rel" ]; then ln -sfn "$TOOLS/$rel" "$BIN/$(basename "$rel")"; fi
done < "$state/links"
if [ -s "$state/sdks" ]; then
    while read -r sdk dir exes; do
        first="${exes%% *}"
        if [ "$update" = 1 ] || ! [ -x "$BIN/$first" ]; then
            [ -n "${indexed:-}" ] || eget sdk index refresh --all </dev/null >/dev/null 2>&1 || warn "The list of Go and Node versions could not be downloaded."
            indexed=1
            # "already exists" is eget saying the newest is the one installed.
            if ! eget sdk install "$sdk@latest" </dev/null >"$state/sdk.log" 2>&1 &&
                ! grep -q 'already exists' "$state/sdk.log"; then
                cat "$state/sdk.log" >&2; warn "$first could not be downloaded (see above). To try again: $again"; continue
            fi
        fi
        newest="$(ls -dt "$TOOLS/share/sdk/$dir"/*/ 2>/dev/null | head -1)"
        newest="${newest%/}"
        [ -n "$newest" ] || continue
        for exe in $exes; do
            if [ -e "$newest/bin/$exe" ]; then ln -sfn "$newest/bin/$exe" "$BIN/$exe"; fi
        done
        # Only the linked version is kept.
        for old in "$TOOLS/share/sdk/$dir"/*; do [ "$old" = "$newest" ] || rm -rf "$old"; done
    done < "$state/sdks"
fi

# ── cc and cargo ────────────────────────────────────────────────────────────
# cc: the system's, else Zig's clang. cargo wants one program named cc, and Rust
# passes --target=x86_64-unknown-linux-gnu where Zig wants x86_64-linux-gnu, so
# each wrapper rewrites the triple.
if have_cc; then
    # A system compiler now: the Zig stand-ins from an earlier rootless run go.
    for t in cc c++ ar ranlib; do
        if grep -qs "js install.sh: Zig's" "$BIN/$t"; then rm -f "$BIN/$t"; fi
    done
elif [ "$want_cc" = 1 ]; then
    UV_TOOL_BIN_DIR="$BIN" uv tool install --quiet ziglang >/dev/null
    for t in cc c++ ar ranlib; do
        cat > "$BIN/$t" <<EOF
#!/bin/sh
# js install.sh: Zig's $t, with Rust target triples rewritten for Zig.
for a; do shift
    case "\$a" in
        --target=*-unknown-linux-*) a="--target=\$(printf %s "\${a#--target=}" | sed 's/-unknown-/-/')" ;;
        # Rust's aarch64 erratum flag, which Zig's linker does not take.
        -Wl,--fix-cortex-a53-843419) continue ;;
    esac
    set -- "\$@" "\$a"
done
exec python-zig $t "\$@"
EOF
        chmod 755 "$BIN/$t"
    done
fi
if ! have cc && have clang; then ln -sfn "$(command -v clang)" "$BIN/cc"; fi
if ! have c++ && have clang++; then ln -sfn "$(command -v clang++)" "$BIN/c++"; fi

if [ "$compile" = 1 ] && ! have cargo; then
    tmp="$(mktemp -d)"
    { fetch "https://static.rust-lang.org/rustup/dist/$rarch-unknown-linux-$libc/rustup-init" "$tmp/rustup-init" &&
        chmod 755 "$tmp/rustup-init" &&
        "$tmp/rustup-init" -y -q --no-modify-path --default-toolchain stable --profile minimal >/dev/null; } ||
        warn "Rust, which compiles js's own programs, could not be installed."
    rm -rf "$tmp"
elif [ "$update" = 1 ] && have rustup; then
    rustup update >/dev/null 2>&1 || warn "Rust could not be updated. To see why: rustup update"
fi

# ── the shell ───────────────────────────────────────────────────────────────
cat > "$TOOLS/env.sh" <<EOF
# Written by js's install.sh: js's tools on PATH, sourced from the top of your
# shell rc files so every shell gets it, interactive or not.
case ":\$PATH:" in *":$BIN:"*) ;; *) PATH="$BIN:\$HOME/.local/bin:\$HOME/.cargo/bin:\$PATH" ;; esac
case ":\${LD_LIBRARY_PATH:-}:" in *":$TOOLS/lib:"*) ;; *) LD_LIBRARY_PATH="$TOOLS/lib\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}" ;; esac
case ":\$PATH:" in *":$TOOLS/share/npm/bin:"*) ;; *) PATH="\$PATH:$TOOLS/share/npm/bin" ;; esac
EGET_CONFIG_DIR="$EGET_CONFIG_DIR"
# npm -g lands here, on PATH, and outlives a node update.
NPM_CONFIG_PREFIX="$TOOLS/share/npm"
COLORTERM="\${COLORTERM:-truecolor}"
export PATH LD_LIBRARY_PATH EGET_CONFIG_DIR NPM_CONFIG_PREFIX COLORTERM
# zsh finds js's Tab completion here when compinit runs, later in ~/.zshrc.
if [ -n "\${ZSH_VERSION:-}" ]; then
    case ":\$FPATH:" in *":\$HOME/.local/share/zsh/site-functions:"*) ;; *) FPATH="\$HOME/.local/share/zsh/site-functions:\$FPATH" ;; esac
fi
EOF
line="[ -f \"$TOOLS/env.sh\" ] && . \"$TOOLS/env.sh\" # js tools"
for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
    case "$rc" in */.zshrc) [ -f "$rc" ] || have zsh || continue ;; esac
    [ -f "$rc" ] || : > "$rc"
    grep -qF "$TOOLS/env.sh" "$rc" && continue
    # The first line, ahead of any "stop here when not interactive" guard.
    { echo "$line"; cat "$rc"; } > "$rc.js-new" && cat "$rc.js-new" > "$rc" && rm -f "$rc.js-new" &&
        say "Added a line to ~/${rc##*/} so that new terminals find js."
done
. "$TOOLS/env.sh"

# ── 4. js, then the hooks ───────────────────────────────────────────────────
if [ "$do_js" = 1 ]; then
    cd "$JS_DIR"
    if [ "$ask" = 1 ]; then just release </dev/tty; else JS_INSTALL_YES=1 just release </dev/null; fi
    trap - EXIT
    JS_PY="$(realpath "$current")/.venv/bin/python"
    export JS_DIR TOOLS BIN JS_HOME JS_PY
    while read -r name hook; do
        TOOL_DIR="$(dirname "$hook")/$name" LIBC="$libc" ARCH="$arch" UPDATE="$update" \
            sh "$state/$name.sh" </dev/null || warn "$name is not set up (see above). To try again: $again"
    done < "$state/hooks"
fi

# ── Tab completion ──────────────────────────────────────────────────────────
# Written by the release just made, from its own options.
completions() { # completions SHELL FILE
    [ "$before" != "$(readlink "$current")" ] || [ ! -f "$2" ] || return 0
    mkdir -p "$(dirname "$2")"
    if "$(dirname "$JS_PY")/js" completions "$1" </dev/null > "$2.js-new"; then mv -f "$2.js-new" "$2"
    else rm -f "$2.js-new"; warn "Tab does not complete js in $1: $2 could not be written."; fi
}
if [ "$do_js" = 1 ]; then
    completions bash "$HOME/.local/share/bash-completion/completions/js"
    completions zsh "$HOME/.local/share/zsh/site-functions/_js"
    completions fish "$HOME/.config/fish/completions/js.fish"
fi

# ── report ──────────────────────────────────────────────────────────────────
missing="" wanted="git eget $(cat "$state/names")"
[ "$want_cc" = 0 ] || wanted="$wanted cc"
[ "$do_js" = 0 ] || wanted="$wanted js"
for t in $wanted; do have "$t" || missing="$missing $t"; done
if [ "$do_js" = 1 ]; then
    now="$(readlink "$current")" open=""
    [ "$(PATH="$terminal_path" command -v js)" = "$launcher" ] || open=" Open a new terminal and type js."
    if [ "$before" = "$now" ]; then say "js is up to date (${now##*/}).$open"
    else
        say "js ${now##*/} is installed.$open"
        say "To update js and its tools later: $again --update"
        [ -n "$before" ] || [ ! -s "$state/skipped" ] || say "These tools have no build for this system, and js works without them: $(tr '\n' ' ' < "$state/skipped")"
    fi
fi
[ -z "$missing" ] || { warn "These are not installed:$missing. To try again: $again"; exit 1; }
