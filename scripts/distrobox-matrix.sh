#!/usr/bin/env bash
# A fleet of distroboxes with js installed the way a user installs it: one box
# per distro below (and an -arm twin where the image has arm64), each made with
# --unshare-all --private-home, then install.sh --full --yes, then a check that
# the tools run and js answers a model. Not a test the suite runs: it takes the
# GPUs' worth of CPU and an hour. Run it by hand after changing install.sh.
#
#   scripts/distrobox-matrix.sh                    every box, one at a time
#   scripts/distrobox-matrix.sh debian-13 alpine-3.23-arm
#   JOBS=3 FRESH=1 scripts/distrobox-matrix.sh     rebuild boxes that exist
#
# Environment:
#   FRESH=1        remove an existing box (and its private home) first
#   JOBS=N         boxes at once (default 1). Each builds js's Rust: an -arm
#                  box under qemu takes 5-9 GB and every core it can get, so
#                  never run -arm boxes side by side on a box someone uses.
#   INSTALL_URL    where install.sh comes from (default: GitHub main)
#   JS_REPO JS_BRANCH   passed to install.sh (test a branch: a git daemon URL)
#   MODEL_URL      the js -u spec for the check turn (default: none, no turn)
#   OUT            logs and the summary (default ~/.local/state/js-distrobox-matrix)
# arm64 needs qemu binfmt on the host (Arch: qemu-user-static-binfmt).
set -euo pipefail

# name                      image                                  arm64?
BOXES="
opensuse-tumbleweed         docker.io/opensuse/tumbleweed          arm
opensuse-leap-16.0          docker.io/opensuse/leap:16.0           arm
rocky-8                     docker.io/rockylinux/rockylinux:8      arm
rocky-10                    docker.io/rockylinux/rockylinux:10     arm
ubuntu-22.04                docker.io/library/ubuntu:22.04         arm
ubuntu-26.04                docker.io/library/ubuntu:26.04         arm
wolfi-rolling               cgr.dev/chainguard/wolfi-base:latest   arm
debian-13                   docker.io/library/debian:13-slim       arm
alpine-3.18                 docker.io/library/alpine:3.18          arm
alpine-3.23                 docker.io/library/alpine:3.23          arm
fedora-41                   docker.io/library/fedora:41            arm
fedora-45                   docker.io/library/fedora:45            arm
slackware-15.0              docker.io/aclemons/slackware:15.0      -
slackware-current           docker.io/aclemons/slackware:current   arm
void-glibc                  ghcr.io/void-linux/void-glibc:latest   arm
void-musl                   ghcr.io/void-linux/void-musl:latest    arm
kali-rolling                docker.io/kalilinux/kali-rolling       arm
gentoo-stage3               docker.io/gentoo/stage3:latest         arm
chimera-musl                docker.io/chimeralinux/chimera:latest  arm
"

# What a box needs before distrobox's own setup runs in it (--pre-init-hooks)
# or after (--init-hooks), keyed by name without -arm.
# void-glibc: the image has no /etc/default/libc-locales, which distrobox edits.
# wolfi: heimdal's su shadows util-linux's, and distrobox needs the latter.
# slackware: slackpkg's GPG key fetch from www.slackware.com times out.
declare -A PRE_INIT=([void-glibc]="xbps-install -Sy glibc-locales"
    [slackware-15.0]="sed -i s/^CHECKGPG=on/CHECKGPG=off/ /etc/slackpkg/slackpkg.conf"
    [slackware-current]="sed -i s/^CHECKGPG=on/CHECKGPG=off/ /etc/slackpkg/slackpkg.conf")
declare -A INIT=([wolfi-rolling]="apk del heimdal")

INSTALL_URL="${INSTALL_URL:-https://raw.githubusercontent.com/jstamagal/js/main/install.sh}"
OUT="${OUT:-$HOME/.local/state/js-distrobox-matrix}"
JOBS="${JOBS:-1}"
mkdir -p "$OUT"
token="${GITHUB_TOKEN:-$(gh auth token 2>/dev/null || true)}"

all() { # every "name image platform" line
    echo "$BOXES" | while read -r name image arm; do
        [ -n "$name" ] || continue
        echo "$name $image linux/amd64"
        [ "$arm" = arm ] && echo "$name-arm $image linux/arm64"
    done
}

exists() { distrobox list 2>/dev/null | awk -F'|' 'NR > 1 { gsub(/ /, "", $2); print $2 }' | grep -qx "$1"; }

one() { # one NAME IMAGE PLATFORM: build the box, install js, check it
    local name=$1 image=$2 platform=$3 log="$OUT/$1.log" start=$SECONDS
    eval "$PRE_INIT_DECL"; eval "$INIT_DECL"
    local home="$HOME/.local/share/distrobox/homes/$name"
    exec >"$log" 2>&1
    echo "== $name: $image $platform $(date -Is)"
    if exists "$name"; then
        if [ "${FRESH:-0}" = 1 ]; then distrobox rm -f "$name"; sudo rm -rf "$home"
        else echo "exists (FRESH=1 rebuilds it)"; fi
    else
        sudo rm -rf "$home"  # a box's root can leave root-owned files in it
    fi
    local base=${name%-arm} hooks=() limits=""
    # qemu turns one Rust build into every core and ~8 GB: cap it.
    [ "$platform" = linux/arm64 ] && limits="--cpus 8 --memory 12g"
    [ -n "${PRE_INIT[$base]:-}" ] && hooks+=(--pre-init-hooks "${PRE_INIT[$base]}")
    [ -n "${INIT[$base]:-}" ] && hooks+=(--init-hooks "${INIT[$base]}")
    exists "$name" || distrobox create --yes --unshare-all --private-home "${hooks[@]}" \
        --image "$image" --name "$name" --additional-flags "--platform $platform $limits"
    distrobox enter "$name" -- true
    # The token rides in a mode-600 file in the box's home, never on a command
    # line where ps shows it; the install reads it and it is deleted after.
    local tokfile="$home/.js-matrix-token"
    if [ -n "$token" ]; then (umask 077; printf %s "$token" > "$tokfile"); fi
    local env='GITHUB_TOKEN=$(cat ~/.js-matrix-token 2>/dev/null)'" JS_REPO=${JS_REPO:-https://github.com/jstamagal/js} JS_BRANCH=${JS_BRANCH:-main}"
    local rc=0
    distrobox enter "$name" -- sh -c "{ curl -fsSL '$INSTALL_URL' || wget -qO- '$INSTALL_URL'; } | $env sh -s -- --full --yes" || rc=$?
    rm -f "$tokfile"
    echo "== install exit $rc after $((SECONDS - start))s"
    # install.sh exits non-zero when a tool it should have installed is
    # missing; this checks the four everything else stands on.
    local check='for t in git cc cargo js; do
        printf "%s: " $t; command -v $t >/dev/null && echo ok || echo MISSING; done'
    [ -n "${MODEL_URL:-}" ] && check="$check; set -o pipefail; cd /tmp && js -u '$MODEL_URL' -p 'Say hello in three words.' 2>&1 | tail -3; echo turn-exit=\$?"
    distrobox enter "$name" -- bash -lc "$check" || rc=$((rc ? rc : 99))
    local missing turn="-"
    missing=$(grep -c ': MISSING' "$log" || true)
    [ -n "${MODEL_URL:-}" ] && { grep -q 'turn-exit=0' "$log" && turn=ok || turn=FAIL; }
    local skipped
    skipped=$(sed -n 's/.*no build for [^:]*: //p' "$log" | tail -1)
    printf '%-26s %-5s install=%-3s missing=%-2s turn=%-4s %5ss  %s\n' "$name" \
        "$([ "$rc" = 0 ] && [ "$missing" = 0 ] && [ "$turn" != FAIL ] && echo PASS || echo FAIL)" \
        "$rc" "$missing" "$turn" "$((SECONDS - start))" "${skipped:+no build: $skipped}" >> "$OUT/summary.txt"
}
export -f one exists
export PRE_INIT_DECL="$(declare -p PRE_INIT)" INIT_DECL="$(declare -p INIT)"
export OUT INSTALL_URL token JS_REPO JS_BRANCH MODEL_URL FRESH

if [ $# -gt 0 ]; then
    want=" $* "; all | while read -r n i p; do case "$want" in *" $n "*) echo "$n $i $p" ;; esac; done
else all; fi > "$OUT/plan"
: > "$OUT/summary.txt"
echo "$(wc -l < "$OUT/plan") boxes, $JOBS at a time; logs in $OUT"
xargs -P "$JOBS" -L 1 bash -c 'one "$@"' _ < "$OUT/plan" || true
sort "$OUT/summary.txt"
