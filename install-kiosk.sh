#!/bin/bash
# =============================================================================
# install-kiosk.sh — install the Raspberry Pi Kiosk stack onto an EXISTING
# Debian 12 (bookworm) system. Works on BOTH arm64 (Raspberry Pi OS / any
# Debian-on-Pi) and amd64/x86-64 machines. No image build required.
#
# Usage:
#   sudo ./install-kiosk.sh                 # install everything (autologin user "kiosk-auto")
#   KIOSK_USER=pi sudo ./install-kiosk.sh   # autologin an EXISTING user instead
#                                           # (its password gets locked — only do this on purpose)
#   KIOSK_HOSTNAME=kiosk1 sudo ./install-kiosk.sh
#   KIOSK_GITHUB_TOKEN=ghp_… sudo ./install-kiosk.sh   # pre-set the self-update token so checks skip GitHub's anonymous rate limit
#   NO_COLOR=1 sudo ./install-kiosk.sh      # plain output (no colors/progress bar)
#
# What it does — 7 steps, each reported as it runs:
#   [1] System check    root, systemd running, architecture, free disk space
#   [2] Packages        audit what is missing and install only that
#                       (live progress bar when run in a terminal)
#   [3] Sanity check    verify every binary the kiosk actually calls exists
#   [4] Kiosk files     copy the overlay into /etc + /usr/local — existing
#                       config.json / boot image are preserved, not clobbered
#   [5] Autologin user  create/lock the kiosk user, add to video/render/input
#   [6] Display manager & services — make sure the system boots to
#                       graphical.target (a fresh Debian minimal install does
#                       NOT — that is why lightdm can be enabled yet never
#                       start), disable any conflicting display manager,
#                       enable all units, validate the LightDM config. No boot
#                       splash is set up — power-on keeps the default RPi
#                       startup; LightDM autologs straight into the browser.
#   [7] Summary         URLs + how to verify after reboot
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OVERLAY="$SCRIPT_DIR/rootfs"
# Dedicated autologin account. A separate name means the installer never has to
# touch an existing login user's password (locking it would break that person's
# SSH/console access). Override with KIOSK_USER=<name> only if you really want
# to reuse an existing account.
KIOSK_USER="${KIOSK_USER:-kiosk-auto}"
KIOSK_HOSTNAME="${KIOSK_HOSTNAME:-}"
# NOTE: keep this defaulted — the script runs under `set -u`, and an unset
# KIOSK_GITHUB_TOKEN used to abort a fresh install at the token step (line ~619).
KIOSK_GITHUB_TOKEN="${KIOSK_GITHUB_TOKEN:-}"

# --- output helpers ---------------------------------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_STEP=$'\033[1;36m'; C_OK=$'\033[1;32m'; C_WARN=$'\033[1;33m'
    C_ERR=$'\033[1;31m';  C_DIM=$'\033[2m';   C_RST=$'\033[0m'
else
    C_STEP=""; C_OK=""; C_WARN=""; C_ERR=""; C_DIM=""; C_RST=""
fi

ok()   { printf '  %s✓%s %s\n' "$C_OK" "$C_RST" "$*"; }
info() { printf '  %s•%s %s\n' "$C_DIM" "$C_RST" "$*"; }
warn() { printf '%s  ⚠ %s%s %s\n' "$C_WARN" "$C_RST" "$*" >&2; }
err()  { printf '%s  ✗ %s%s %s\n' "$C_ERR" "$C_RST" "$*" >&2; }

TOTAL_STEPS=7
step() { # step <n> <title>
    printf '\n%s==> [%d/%d] %s%s\n' "$C_STEP" "$1" "$TOTAL_STEPS" "$2" "$C_RST"
}

# Prove we're alive while a slow command runs: animated dots + elapsed seconds
# on one line (terminal only). The command's own output is shown afterwards.
heartbeat() { # heartbeat <label> -- <command...>
    local label="$1"; shift
    [ "${1:-}" = "--" ] && shift
    if [ ! -t 1 ] || [ -n "${NO_COLOR:-}" ]; then
        printf '  %s…%s %s\n' "$C_DIM" "$label" "$C_RST"
        "$@"
        return $?
    fi
    local t=0 dots pid rc tmp
    tmp="$(mktemp)"
    ( "$@" >"$tmp" 2>&1 ) &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        case $((t % 4)) in
            0) dots="·";; 1) dots="··";; 2) dots="···";; *) dots="····";;
        esac
        printf '\r  %s%s %s (%ds)%s' "$C_DIM" "$dots" "$label" "$t" "$C_RST"
        sleep 1
        t=$((t + 1))
    done
    wait "$pid"; rc=$?
    if [ -s "$tmp" ]; then cat "$tmp"; fi
    rm -f "$tmp"
    printf '\r\033[2K'   # clear the heartbeat line
    return $rc
}

if [ ! -d "$OVERLAY" ]; then
    err "overlay directory not found at $OVERLAY — run this script from the Kiosk repo."
    exit 1
fi

# =============================================================================
step 1 "System check"
# =============================================================================
if [ "$(id -u)" -ne 0 ]; then
    err "must run as root (try: sudo ./install-kiosk.sh)"
    exit 1
fi
ok "running as root"

OS_PRETTY="$(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-unknown OS}" || echo 'unknown OS')"
ARCH="$(dpkg --print-architecture 2>/dev/null)" \
    || { err "dpkg not found — this installer needs a Debian/Ubuntu system"; exit 1; }
case "$ARCH" in
    arm64|amd64) ok "target arch: $ARCH ($(uname -m))" ;;
    *)           warn "architecture '$ARCH' is untested — continuing anyway" ;;
esac
ok "OS: $OS_PRETTY"

if [ ! -d /run/systemd/system ]; then
    warn "systemd is not running (container/chroot?) — files will be installed and units enabled offline, but services cannot start here"
fi

AVAIL_KB="$(df --output=avail -k / 2>/dev/null | tail -n1 | tr -d '[:space:]' || true)"
case "$AVAIL_KB" in
    ''|*[!0-9]*) : ;;
    *) if [ "$AVAIL_KB" -lt 1500000 ]; then
           warn "only $((AVAIL_KB/1024)) MB free on / — the kiosk stack needs ~1 GB"
       else
           ok "disk space: $((AVAIL_KB/1024)) MB free on /"
       fi ;;
esac

# Detect an existing installation so we can report this as an update and only
# touch what is actually missing or changed.
ALREADY_INSTALLED=0
if id "$KIOSK_USER" >/dev/null 2>&1 && [ -f /usr/local/bin/kiosk-admin.py ]; then
    ALREADY_INSTALLED=1
fi
if [ "$ALREADY_INSTALLED" = 1 ]; then
    printf '  %s↻ existing kiosk installation detected — updating in place (only what is missing or changed)%s\n' "$C_DIM" "$C_RST"
else
    printf '  %s· fresh install — setting up the full kiosk stack%s\n' "$C_DIM" "$C_RST"
fi

# =============================================================================
step 2 "Packages"
# =============================================================================
export DEBIAN_FRONTEND=noninteractive
# network-manager + wpasupplicant are installed for optional Wi-Fi/wired
# management from the admin panel (best-effort only). The installer does NOT
# force them as the active network manager on a fresh install — doing that with
# no connection profile leaves a freshly booted device with no IP. They are used
# later by kiosk-provision's /boot/network-config fallback.
# lightdm-gtk-greeter is a deliberate fallback: if autologin ever fails you get
# a visible login screen instead of an unexplained black box.
# openbox is a tiny window manager: the kiosk session has no desktop, and
# without one Chromium's --kiosk fullscreen request is ignored — the browser
# opens as a half-size window instead of filling the screen.
# unclutter: hides the mouse pointer after 30 s of inactivity (kiosk sessions
# must not show a cursor sitting on screen).
# NOTE: Plymouth is intentionally NOT installed on this build. There is no boot
# or greeter splash at all — startup is left exactly as the base RPi install
# (no cmdline tuning, no background image). Plymouth previously kernel-panicked
# this build at power-on, so it was removed entirely.
PKGS='openssh-server lightdm lightdm-gtk-greeter xorg xserver-xorg-core xserver-xorg-input-libinput xinit x11-utils x11-xserver-utils dbus-x11 scrot chromium openbox unclutter cups cups-client cups-ipp-utils novnc x11vnc websockify network-manager wpasupplicant iw python3 python3-yaml curl ca-certificates fonts-liberation iproute2'

# --- browser: Thorium on Raspberry Pi (arm64) ------------------------------
# Thorium is a Chromium fork that renders identically but is faster on Pi
# (SIMD/LTO builds). The apt mirror dl.thorium.rocks is amd64-only, so on arm64
# we download the latest official arm64 .deb from the active Thorium releases and
# install it via apt — dependencies and progress handled like any other package.
# Existing devices pick it up when the installer re-runs (idempotent: skips if
# already installed). If resolution/download/install fails we keep Chromium so a
# fresh install never breaks. On non-arm64 we keep plain Chromium.
install_thorium_arm64() {
    command -v thorium >/dev/null 2>&1 && { info "Thorium already installed — leaving it as-is"; return 0; }
    info "resolving latest Thorium (arm64) release ..."
    local token="" url tmp rc=1 resp
    [ -n "${KIOSK_GITHUB_TOKEN:-}" ] && token="--header 'Authorization: Bearer ${KIOSK_GITHUB_TOKEN}'"
    # Grab the current release's *_arm64.deb download URL straight from GitHub. The
    # URL embeds the release tag, so no separate field parsing is needed (and the
    # API JSON has a space after "tag_name", which breaks naive grep).
    resp="$(curl -fsS $token "https://api.github.com/repos/gz83/thorium/releases/latest" 2>/dev/null)"
    [ -n "$resp" ] || { warn "could not reach GitHub to resolve Thorium — keeping Chromium"; return 1; }
    url="$(printf '%s' "$resp" | grep -oE 'https://github\.com/gz83/thorium/releases/download/[^"]*_arm64\.deb' | head -1)"
    if [ -z "$url" ]; then
        warn "could not resolve Thorium arm64 .deb — keeping Chromium"
        return 1
    fi
    info "downloading ${url##*/} ..."
    tmp="$(mktemp /tmp/thorium-arm64-XXXX.deb)"
    if curl -fL --progress-bar --max-time=300 -o "$tmp" "$url" 2>/dev/null && [ -s "$tmp" ]; then
        info "installing Thorium ..."
        apt-get update -qq >/dev/null 2>&1 || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y "$tmp" >/dev/null 2>&1
        rc=$?
        rm -f "$tmp"
        if [ "$rc" -eq 0 ]; then ok "Thorium installed"; else warn "Thorium install failed — keeping Chromium"; return 1; fi
    else
        warn "download of Thorium failed — keeping Chromium"; rm -f "$tmp"; return 1
    fi
    return 0
}

MISSING=""
for p in $PKGS; do
    dpkg -s "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"
done

if [ -z "$MISSING" ]; then
    ok "all $(echo $PKGS | wc -w) required packages already present — nothing to install"
else
    COUNT=$(echo $MISSING | wc -w)
    printf '  %sinstalling %d package(s):%s%s\n' "$C_DIM" "$COUNT" "$C_RST" "$MISSING"

    # apt_size_to_bytes — turn an apt human size ("45.6 MB", "157 kB", or plain
    # bytes) into integer bytes. Only used for a visual estimate, so 1024-based
    # units are fine. Always prints a trailing newline so piped values don't
    # concatenate into one huge number.
    apt_size_to_bytes() {
        local s="$1" num mult
        [ -z "$s" ] && { printf '0\n'; return 0; }
        num=$(printf '%s' "$s" | grep -oE '[0-9]+(\.[0-9]+)?' | head -1)
        [ -z "$num" ] && { printf '0\n'; return 0; }
        if   printf '%s' "$s" | grep -qiE 'g'; then mult=1073741824
        elif printf '%s' "$s" | grep -qiE 'm'; then mult=1048576
        elif printf '%s' "$s" | grep -qiE 'k'; then mult=1024
        else mult=1; fi
        awk "BEGIN{printf \"%d\n\", ($num)*$mult}"
    }

    # draw_bar <pct 0-100> [width] — one progress bar, no newline.
    draw_bar() {
        local pct="$1" w="${2:-40}" i fill bar=""
        fill=$(( pct * w / 100 )); [ "$fill" -gt "$w" ] && fill=$w; [ "$fill" -lt 0 ] && fill=0
        for ((i = 0; i < w; i++)); do
            if [ "$i" -lt "$fill" ]; then bar="${bar}█"; else bar="${bar}░"; fi
        done
        printf '[%s] %3d%%' "$bar" "$pct"
    }

    # human_bytes <bytes> -> "124.0 MB" (human-readable, always a newline).
    human_bytes() {
        local b="${1:-0}"
        awk "BEGIN{v=$b; if(v>=1073741824) printf \"%.1f GB\", v/1073741824; else if(v>=1048576) printf \"%.1f MB\", v/1048576; else if(v>=1024) printf \"%.1f kB\", v/1024; else printf \"%d B\", v}"
    }

    # render_download <log> <total_bytes> <dl_bytes> <total_files> <elapsed_s>
    # Download phase: a byte-level bar (sum of Get/Ign archive sizes vs the total
    # from --print-uris) so a huge single file like chromium advances smoothly
    # instead of sitting at "one file left" for a long time. Falls back to a
    # per-file bar if apt reports no sizes. The elapsed-seconds counter is always
    # shown, so even a frozen bar tells you work is still going.
    render_download() {
        local f="$1" tb="${2:-0}" db="${3:-0}" tf="${4:-0}" t="$5" pct
        if [ "${tb:-0}" -gt 0 ]; then
            pct=$(( db * 100 / tb )); [ "$pct" -gt 100 ] && pct=100
            printf '\r\033[2K'; draw_bar "$pct" 40
            printf '   %s   %s / %s   %ss' \
                "downloading" "$(human_bytes "$db")" "$(human_bytes "$tb")" "$t"
        else
            # Total unknown (apt gave no sizes): show honest advancing bytes + files.
            printf '\r\033[2K'; printf '   %s   %s (%s files)   %ss' \
                "downloading" "$(human_bytes "$db")" "${tf:-0}" "$t"
        fi
    }

    # render_install <log> <total_pkgs> <dl_bytes> <elapsed_s>
    # Install phase: a single Arch/paradox-style line. The bar tracks packages
    # that have actually reached "Setting up ... done" against the real total from
    # a dry run, so it never falsely reports 100% while the tail of the install
    # crawls. Shows installed X/Y, the package apt is handling right now (with its
    # stage), downloaded bytes and elapsed seconds — one live line that clears and
    # redraws in place every second instead of stacking new lines.
    render_install() {
        local f="$1" tp="${2:-0}" dld="${3:-0}" t="${4:-0}"
        local -a order=(); declare -A ST=(); local nm
        while IFS= read -r nm; do [ -n "$nm" ] && ST["$nm"]=installed; done \
            < <(grep -E '^Setting up ' "$f" 2>/dev/null | sed -E 's/^Setting up //; s/ .*//')
        while IFS= read -r nm; do
            [ -n "$nm" ] && [ "${ST[$nm]:-}" != "installed" ] && ST["$nm"]=unpacking
        done < <(grep -E '^Unpacking ' "$f" 2>/dev/null | sed -E 's/^Unpacking //; s/ .*//')
        while IFS= read -r nm; do [ -n "$nm" ] && order+=("$nm"); done \
            < <(grep -E '^(Unpacking|Setting up)' "$f" 2>/dev/null \
                 | sed -E 's/^((Unpacking )|(Setting up ))//; s/ .*//' | awk '!seen[$0]++')
        local n=${#order[@]} ic=0 i start name state lastline ap astage total pct
        for nm in "${order[@]:-}"; do
            [ -n "$nm" ] && [ "${ST[$nm]:-pending}" = "installed" ] && ic=$((ic + 1))
        done
        lastline="$(grep -E '^(Unpacking|Setting up)' "$f" 2>/dev/null | tail -1 || true)"
        if [ -n "$lastline" ]; then
            ap="$(printf '%s' "$lastline" | sed -E 's/^(Unpacking |Setting up )//; s/ .*//')"
            astage="waiting"; printf '%s' "$lastline" | grep -q '^Setting up' && astage="setting up"
            printf '%s' "$lastline" | grep -q '^Unpacking' && astage="unpacking"
        else ap=""; astage="downloading"; fi
        total="${tp:-$n}"; [ "$total" -lt 1 ] && total=$n
        pct=$(( ic * 100 / total )); [ "$pct" -gt 100 ] && pct=100
        printf '\r\033[2K'; draw_bar "$pct" 40
        printf '   %s   %s/%s   %-18s   %ss' \
            "installing" "$ic" "$total" "${ap:-—}" "$t"
    }

    # install_with_progress — run apt in the background while a watcher redraws
    # the paradox view every second. Output is line-buffered (stdbuf) so progress
    # flushes promptly instead of arriving in big stale chunks. On a non-tty (or
    # NO_COLOR) it streams apt's own output directly. The install counter is
    # honest: it counts packages that have actually reached "Setting up ... done",
    # taken against the real total from a dry run, so it never reports 100% while
    # the tail of the install is still running.
    stream_install() { # non-TTY fallback: live installed X/Y + elapsed so stalls are always visible
        local pkgs="$*" tmp pid t rc total ic fin
        total="$(apt-get -s install -y --no-install-recommends $pkgs 2>/dev/null \
                    | grep -cE '^Setting up ' || true)"
        [ "${total:-0}" -lt 1 ] && total="$(printf '%s' "$pkgs" | wc -w | tr -d '[:space:]')"
        tmp="$(mktemp)"; : > "$tmp"
        if command -v stdbuf >/dev/null 2>&1; then
            ( stdbuf -oL -eL apt-get install -y --no-install-recommends $pkgs >"$tmp" 2>&1 ) &
        else
            ( apt-get install -y --no-install-recommends $pkgs >"$tmp" 2>&1 ) &
        fi
        pid=$!; t=0
        while kill -0 "$pid" 2>/dev/null; do
            sleep 1; t=$((t + 1))
            ic="$(grep -cE '^Setting up ' "$tmp" 2>/dev/null || true)"
            printf '\r  installing… %s/%s packages   %ss   ' "${ic:-0}" "$total" "$t"
        done
        wait "$pid"; rc=$?
        fin="$(grep -cE '^Setting up ' "$tmp" 2>/dev/null || true)"
        if [ "$rc" -eq 0 ]; then
            printf '\r  %sinstalled %s/%s packages   %ss%s\n' "$C_OK" "${fin:-0}" "$total" "$t" "$C_RST"
        else
            printf '\r  %sfailed after %ss (%s/%s)%s\n' "$C_ERR" "$t" "${fin:-0}" "$total" "$C_RST"
        fi
        grep -E '^(Fetched|fetched)' "$tmp" | tail -1 | sed 's/^/    /' || true
        rm -f "$tmp"
        return $rc
    }

    install_with_progress() {
        local pkgs="$*" tmp pid t rc tb tf total_pkgs df dld ic cp ap astage lastline nm uris
        if [ ! -t 1 ] || [ -n "${NO_COLOR:-}" ]; then
            stream_install "$pkgs"
            return $?
        fi
        # Real total = every package apt will configure (includes dependencies),
        # from a dry run so the counter stays honest with a big dep tree.
        uris="$(apt-get --print-uris install -y --no-install-recommends $pkgs 2>/dev/null || true)"
        tb="$(printf '%s\n' "$uris" | sed -n "s/^['X][^']*'[[:space:]]*\([0-9][0-9]*\).*/\1/p" \
                | awk '{s+=$1} END{print s+0}' || true)"
        total_pkgs="$(apt-get -s install -y --no-install-recommends $pkgs 2>/dev/null \
                        | grep -cE '^Setting up ' || true)"
        tmp="$(mktemp)"; : > "$tmp"
        if command -v stdbuf >/dev/null 2>&1; then
            ( stdbuf -oL -eL apt-get install -y --no-install-recommends $pkgs >"$tmp" 2>&1 ) &
        else
            ( apt-get install -y --no-install-recommends $pkgs >"$tmp" 2>&1 ) &
        fi
        pid=$!
        t=0
        while kill -0 "$pid" 2>/dev/null; do
            sleep 1
            t=$((t + 1))
            df="$(grep -cE '^(Get|Ign):' "$tmp" 2>/dev/null || true)"
            dld="$(grep -E '^(Get|Ign):' "$tmp" 2>/dev/null \
                    | grep -oE '\[[0-9.]+[[:space:]]*[KMGkmg]B\]' \
                    | tr -d '[] ' | { while read s; do apt_size_to_bytes "$s"; done } \
                    | awk '{s+=$1} END{print s+0}' || true)"
            [ -z "$dld" ] && dld=0
            if grep -qE '^(Unpacking|Setting up)' "$tmp" 2>/dev/null; then
                render_install "$tmp" "${total_pkgs:-0}" "$dld" "$t"
            else
                render_download "$tmp" "${tb:-0}" "$dld" "${df:-0}" "$t"
            fi
        done
        wait "$pid"; rc=$?
        # Final frame: completed list + running totals, then clear the line.
        df="$(grep -cE '^(Get|Ign):' "$tmp" 2>/dev/null || true)"
        dld="$(grep -E '^(Get|Ign):' "$tmp" 2>/dev/null \
                | grep -oE '\[[0-9.]+[[:space:]]*[KMGkmg]B\]' \
                | tr -d '[] ' | { while read s; do apt_size_to_bytes "$s"; done } \
                | awk '{s+=$1} END{print s+0}' || true)"
        [ -z "$dld" ] && dld=0
        if grep -qE '^(Unpacking|Setting up)' "$tmp" 2>/dev/null; then
            render_install "$tmp" "${total_pkgs:-0}" "$dld" "$t"
        else
            render_download "$tmp" "${tb:-0}" "$dld" "${df:-0}" "$t"
        fi
        printf '\n'   # commit the final frame so it stays visible on its own line
        grep -E '^(Fetched|E:|Err|W:)' "$tmp" | sed 's/^/    /' || true
        rm -f "$tmp"
        return $rc
    }

    attempt=1
    until heartbeat "updating package lists" -- apt-get update -qq \
            && install_with_progress $MISSING; do
        attempt=$((attempt + 1))
        if [ "$attempt" -gt 3 ]; then
            err "package installation keeps failing — check network/mirrors."
            exit 1
        fi
        warn "apt failed (attempt $((attempt-1))), retrying in 5 s..."
        sleep 5
    done
    ok "packages installed"
fi

# On Raspberry Pi (arm64) add Thorium on top of the base packages. Idempotent;
# falls back to Chromium if anything fails so a fresh install never breaks.
if [ "$ARCH" = "arm64" ]; then
    install_thorium_arm64 || true
fi

# =============================================================================
# Display — Raspberry Pi 5 / vc4 KMS
# -----------------------------------------------------------------------------
# The base RPi image ships xserver-xorg-video-all, which pulls in the legacy
# xf86-video-fbdev DDX. On RPi 5 (trixie, KMS-only) fbdev crashes X with
# "Cannot run in framebuffer mode" -> X never starts and you get a black screen
# with just a blinking cursor. The vc4 GPU must run on the KMS modesetting driver
# instead (see etc/X11/xorg.conf.d/99-vc4.conf, installed above). RPi-only;
# harmless elsewhere.
# =============================================================================
IS_RPI=0
if [ -r /proc/device-tree/model ] && grep -qi 'raspberry' /proc/device-tree/model 2>/dev/null; then
    IS_RPI=1
fi
if [ "$IS_RPI" = "1" ]; then
    if dpkg -l 2>/dev/null | grep -q '^ii[[:space:]]\+xserver-xorg-video-fbdev'; then
        info "removing legacy fbdev X driver (crashes X on RPi 5 KMS)"
        DEBIAN_FRONTEND=noninteractive apt-get remove -y xserver-xorg-video-fbdev >/dev/null 2>&1 \
            && ok "fbdev removed" || warn "could not remove fbdev"
    else
        info "fbdev already absent"
    fi
    if ! dpkg -s xserver-xorg-video-modesetting >/dev/null 2>&1; then
        info "installing xserver-xorg-video-modesetting (KMS driver for vc4)"
        DEBIAN_FRONTEND=noninteractive apt-get install -y xserver-xorg-video-modesetting >/dev/null 2>&1 \
            && ok "modesetting installed" || warn "could not install modesetting"
    else
        info "modesetting already present"
    fi
    if ! grep -q '^dtoverlay=vc4-kms-v3d' /boot/config.txt 2>/dev/null; then
        info "enabling full KMS (dtoverlay=vc4-kms-v3d) in /boot/config.txt"
        printf 'dtoverlay=vc4-kms-v3d\n' | tee -a /boot/config.txt >/dev/null 2>&1 \
            && ok "full KMS enabled" || warn "could not update /boot/config.txt"
    else
        info "full KMS already enabled in config.txt"
    fi
fi

# =============================================================================
step 3 "Sanity check — required binaries"
# =============================================================================
# Browser binary name for the sanity check: Thorium on arm64 when present, else
# Chromium. Kept as a variable so all three browser checks below stay in sync.
if [ "$ARCH" = "arm64" ] && command -v thorium >/dev/null 2>&1; then
    BROWSER_BIN_NAME="thorium"
else
    BROWSER_BIN_NAME="chromium"
fi
MISSING_BIN=""
for b in "$BROWSER_BIN_NAME" openbox unclutter lpstat nmcli xrandr xdpyinfo lightdm x11vnc websockify sshd; do
    command -v "$b" >/dev/null 2>&1 || MISSING_BIN="$MISSING_BIN $b"
done
# novnc is a file package (no binary) — check its web client instead.
[ -f /usr/share/novnc/vnc.html ] || MISSING_BIN="$MISSING_BIN novnc-web-client"
# A package can be "installed" per dpkg (step 2) yet missing its binary here —
# a partial/failed install. When something's missing we don't just warn: we
# install or reinstall the package that provides each binary, re-check, and abort
# if it still can't be fixed. Healthy installs skip this entirely.
pkg_for_bin() {
    case "$1" in
        thorium)           echo thorium-browser;;
        chromium)          echo chromium;;
        openbox)           echo openbox;;
        unclutter)         echo unclutter;;
        lpstat)            echo cups-client;;
        nmcli)             echo network-manager;;
        xrandr|xdpyinfo|xwininfo|xhost) echo x11-utils;;
        lightdm)           echo lightdm;;
        x11vnc)            echo x11vnc;;
        websockify)        echo websockify;;
        sshd)              echo openssh-server;;
        *)                 echo "$1";;   # same-named fallback
    esac
}
if [ -n "$MISSING_BIN" ]; then
    ok "missing components detected — installing to fix:$MISSING_BIN"
    apt-get update -qq || warn "apt-get update failed; continuing with install anyway"
    for b in $MISSING_BIN; do
        if [ "$b" = "novnc-web-client" ]; then continue; fi
        pkg="$(pkg_for_bin "$b")"
        if ! apt-get install -y "$pkg" >/dev/null 2>&1; then warn "install of $pkg failed"; fi
    done
    # Re-check: anything still missing is present-but-broken → force reinstall.
    MISSING_BIN=""
    for b in "$BROWSER_BIN_NAME" openbox unclutter lpstat nmcli xrandr xdpyinfo lightdm x11vnc websockify sshd; do
        command -v "$b" >/dev/null 2>&1 || MISSING_BIN="$MISSING_BIN $b"
    done
    [ -f /usr/share/novnc/vnc.html ] || MISSING_BIN="$MISSING_BIN novnc-web-client"
    for b in $MISSING_BIN; do
        if [ "$b" = "novnc-web-client" ]; then continue; fi
        pkg="$(pkg_for_bin "$b")"
        warn "reinstalling $pkg (binary still missing)"
        if ! apt-get install --reinstall -y "$pkg" >/dev/null 2>&1; then warn "reinstall of $pkg failed"; fi
    done
fi

# Final verification — abort rather than ship a broken kiosk.
MISSING_BIN=""
for b in "$BROWSER_BIN_NAME" openbox unclutter lpstat nmcli xrandr xdpyinfo lightdm x11vnc websockify sshd; do
    command -v "$b" >/dev/null 2>&1 || MISSING_BIN="$MISSING_BIN $b"
done
[ -f /usr/share/novnc/vnc.html ] || MISSING_BIN="$MISSING_BIN novnc-web-client"
if [ -n "$MISSING_BIN" ]; then
    err "required components still missing after install attempt:$MISSING_BIN — aborting"
    exit 1
else
    ok "all required binaries present ($BROWSER_BIN_NAME, openbox, unclutter, lightdm, xrandr, xdpyinfo, x11vnc, websockify, sshd, lpstat, nmcli) + noVNC web client"
fi

# =============================================================================
step 4 "Kiosk files"
# =============================================================================
FILES_UPDATED=0     # installed or refreshed (old copy backed up first)
FILES_CURRENT=0     # already identical on disk — left untouched
FILES_KEPT=0        # user data preserved (config.json, boot image)

# NOTE: explicit modes — when this repo lives on Windows/drvfs, stat reports
# 755 for every file and we would ship world-writable configs.
install_file() { # install_file <overlay-relative-path> [preserve-if-exists]
    local src="$OVERLAY/$1" dst="/$1" mode=644
    case "$1" in *.py|*.sh) mode=755 ;; esac
    if [ ! -f "$src" ]; then warn "missing in repo: $1"; return 0; fi
    mkdir -p "$(dirname "$dst")"
    # Normalize the source before comparing or installing so a Windows-edited
    # overlay (CRLF) can't break LF-only parsers on target — Plymouth's INI
    # reader, e.g., would look for two-step\r.so and fail to load. Text files
    # get trailing CR stripped; binaries are copied verbatim. Normalize into a
    # temp so the idempotency check below compares exactly what we write.
    local norm="$dst.norm.$$"
    if LC_ALL=C tr -d '\0' < "$src" | cmp -s - "$src"; then
        sed 's/\r$//' "$src" > "$norm"
    else
        cp "$src" "$norm"
    fi
    if [ "${2:-}" = "preserve" ] && [ -e "$dst" ]; then
        FILES_KEPT=$((FILES_KEPT + 1))
        printf '  %s↺%s kept existing %s (not modified)\n' \
            "$C_DIM" "$C_RST" "$1"
        rm -f "$norm"
        return 0
    fi
    # Already installed, byte-identical and with the right mode? Leave it alone —
    # no rewrite, no new backup, no mtime churn on SD cards.
    if [ -f "$dst" ] && cmp -s "$norm" "$dst" \
            && [ "$(stat -c '%a' "$dst" 2>/dev/null)" = "$mode" ]; then
        FILES_CURRENT=$((FILES_CURRENT + 1))
        printf '  %s✓%s %s (already up to date)\n' "$C_DIM" "$C_RST" "$1"
        rm -f "$norm"
        return 0
    fi
    if [ -f "$dst" ]; then cp -a "$dst" "$dst.bak.$(date +%s)"; fi
    install -m "$mode" "$norm" "$dst"
    FILES_UPDATED=$((FILES_UPDATED + 1))
    printf '  %s✓%s %s\n' "$C_OK" "$C_RST" "$1"
}

install_file etc/kiosk/config.json preserve
install_file etc/lightdm/lightdm.conf.d/10-kiosk.conf
install_file etc/X11/xorg.conf.d/99-vc4.conf
install_file etc/systemd/system/kiosk-admin.service
install_file etc/systemd/system/kiosk-scheduler.service
install_file etc/systemd/system/kiosk-vnc.service
# Boot speedup: full-unit shadows of systemd-user-sessions and ssh that drop
# their After=network.target ordering, so lightdm/kiosk autologin and the web
# panel don't wait for NetworkManager (~4 s earlier UI). Drop-ins can't remove
# dependencies (empty After= resets are ignored), hence whole-file replacements.
install_file etc/systemd/system/systemd-user-sessions.service
install_file etc/systemd/system/ssh.service
# Crash-guard watchdog unit + timer (periodic health check + reboot escalation)
install_file etc/systemd/system/kiosk-watchdog.service
install_file etc/systemd/system/kiosk-watchdog.timer
# Network guard: detects a dead default route/DNS and restarts NetworkManager,
# escalating to a reboot if the network stays down (~10 min).
install_file etc/systemd/system/kiosk-netguard.service
install_file etc/systemd/system/kiosk-netguard.timer
# Page-health guard: probes Chromium's CDP endpoint; relaunches the browser if
# it stops responding for ~6 min (kiosk-session.sh brings it back up).
install_file etc/systemd/system/kiosk-pagehealth.service
install_file etc/systemd/system/kiosk-pagehealth.timer
# SD-card friendly: cap journald so the system stops accumulating gigabytes
# of logs (flash wear). Chromium runs with its whole profile in RAM (/run, see
# tmpfiles.d below) plus --disable-logging, so it writes nothing to the SD card.
install_file etc/systemd/journald.conf.d/kiosk.conf
# Pre-create Chromium's RAM-backed profile dir so cache/cookies/history never hit
# the SD card (a kiosk needs nothing persisted across reboot).
install_file etc/tmpfiles.d/chromium-kiosk.conf
# Silence boot-time noise: cups-filters asks for printer kernel modules that
# modern kernels don't have (3 "Failed to find module" errors per boot) — an
# empty shadow file stops systemd-modules-load from requesting them.
install_file etc/modules-load.d/cups-filters.conf
install_file usr/local/bin/kiosk-admin.py
install_file usr/local/bin/kiosk-provision.py
install_file usr/local/bin/kiosk-launch.sh
install_file usr/local/bin/kiosk-session.sh
install_file usr/local/bin/kiosk-scheduler.py
install_file usr/local/bin/kiosk-idle.py
install_file usr/local/bin/kiosk-vnc.sh
# Crash-guard watchdog: restarts dead/hung services and reboots after N failed
# attempts (driven by kiosk-watchdog.timer). See kiosk-watchdog.py.
install_file usr/local/bin/kiosk-watchdog.py
# Network guard script (run by kiosk-netguard.timer): checks default route +
# DNS of the configured home host; 3 fails -> restart NetworkManager,
# 10 fails (~10 min) -> reboot. Guards against a dead IPv4 stack.
install_file usr/local/bin/kiosk-netguard.sh
# Page-health script (run by kiosk-pagehealth.timer): checks Chromium CDP
# (:9222/json/version + page targets); pkill on repeated failure so the
# session supervisor relaunches a fresh browser.
install_file usr/local/bin/kiosk-pagehealth.sh
install_file usr/local/share/kiosk/admin.html
# admin.css + admin-ui.js are referenced by admin.html and served by kiosk-admin.py
# (/admin.css, /admin-ui.js). They MUST be shipped or the login/admin page loads
# with no styling/JS (blank white page) -> 404. This was a long-standing gap.
install_file usr/local/share/kiosk/admin.css
install_file usr/local/share/kiosk/admin-ui.js
install_file usr/local/share/kiosk/about.html
install_file usr/local/share/kiosk/demo.html
# Brand logo: served at /logo.svg + /logo-mark.svg (favicon, login/sidebar/about/demo).
install_file usr/local/share/kiosk/logo.svg
install_file usr/local/share/kiosk/logo-mark.svg
install_file usr/local/share/kiosk/boot-image.png preserve
install_file usr/local/share/kiosk/splash.png
install_file usr/local/share/kiosk/fonts/inter.woff2
install_file usr/local/share/kiosk/fonts/inter-tight.woff2
# Build marker: short git hash of THIS build so the admin panel can show
# v{version}-{hash} (e.g. v2.6.4-e3fa212) and the updater can tell whether local
# files match GitHub. Resolution order:
#   1) a valid short-hash shipped in the overlay (baked at zip-build time),
#   2) an existing valid short-hash already on the device (idempotent update),
#   3) KIOSK_BUILD_HASH env, else git (env var / SCRIPT_DIR / any parent dir),
#   4) the placeholder fallback only if none of the above yield a hash.
COMMIT_DST="/usr/local/share/kiosk/COMMIT"
build_hash=""
is_short_hash() { printf '%s' "$1" | grep -qE '^[0-9a-f]{7}$'; }
# (1) overlay-shipped value, e.g. from the distribution zip
oc=""; [ -f "$OVERLAY/usr/local/share/kiosk/COMMIT" ] && oc="$(tr -d '[:space:]' < "$OVERLAY/usr/local/share/kiosk/COMMIT")"
is_short_hash "$oc" && build_hash="$oc"
# (2) existing on-device value
if [ -z "$build_hash" ] && [ -f "$COMMIT_DST" ]; then
    dc="$(tr -d '[:space:]' < "$COMMIT_DST")"; is_short_hash "$dc" && build_hash="$dc"
fi
# (3) env / git detection (walk up parents so an extracted copy near a repo works)
if [ -z "$build_hash" ]; then
    if [ -n "${KIOSK_BUILD_HASH:-}" ]; then build_hash="${KIOSK_BUILD_HASH}"
    elif command -v git >/dev/null 2>&1; then
        d="$SCRIPT_DIR"; while [ "$d" != "/" ]; do [ -e "$d/.git" ] && break; d="$(dirname "$d")"; done
        if [ -e "$d/.git" ]; then build_hash="$(git -C "$d" rev-parse --short HEAD 2>/dev/null || echo)"; fi
    fi
fi
# (4) fallback
[ -n "$build_hash" ] || build_hash="__KIOSK_BUILD_HASH__"
printf '%s\n' "$build_hash" > "$COMMIT_DST"
install_file usr/share/xsessions/kiosk.desktop

if [ "$ALREADY_INSTALLED" = 1 ]; then
    ok "update complete: $FILES_UPDATED file(s) refreshed, $FILES_CURRENT already current, $FILES_KEPT user file(s) untouched"
else
    ok "$FILES_UPDATED file(s) installed, $FILES_KEPT existing file(s) preserved"
fi
[ -x /usr/local/bin/kiosk-session.sh ] \
    && ok "kiosk-session.sh is executable" \
    || warn "kiosk-session.sh is not executable — LightDM would fail to start the session"

# =============================================================================
step 5 "Autologin user '$KIOSK_USER'"
# =============================================================================
if id "$KIOSK_USER" >/dev/null 2>&1; then
    if [ "$KIOSK_USER" != "kiosk-auto" ]; then
        warn "user '$KIOSK_USER' already exists — reusing it (its password will be locked below)"
    else
        ok "user 'kiosk-auto' already exists from a previous install — reusing it"
    fi
else
    useradd -m -s /bin/bash "$KIOSK_USER"
    ok "created dedicated autologin user '$KIOSK_USER' (no existing account touched)"
fi
usermod -p '*' "$KIOSK_USER"   # lock password — autologin only, no login possible
ok "password locked (autologin only; use SSH for admin access)"
for g in video render input plugdev; do
    getent group "$g" >/dev/null || groupadd "$g" 2>/dev/null || true
    usermod -aG "$g" "$KIOSK_USER"
done
ok "added to groups: video, render, input, plugdev (camera + GPU access)"

# The browser launcher writes its per-page CSS override (custom.css) into this
# dir on every launch. On a fresh install the installer creates these files as
# root, so make the dir owned by the autologin user — otherwise the write fails
# silently and configured selectors (e.g. hiding a website's top nav bar) do
# nothing. Safe to re-run on updates.
if chown "$KIOSK_USER":"$KIOSK_USER" /usr/local/share/kiosk 2>/dev/null; then
    ok "made /usr/local/share/kiosk writable by '$KIOSK_USER' (browser CSS override)"
else
    ok "/usr/local/share/kiosk already owned by '$KIOSK_USER'"
fi

# If the autologin user is not "kiosk", point the configs at it.
if [ "$KIOSK_USER" != "kiosk" ]; then
    sed -i "s/^autologin-user=.*/autologin-user=$KIOSK_USER/" \
        /etc/lightdm/lightdm.conf.d/10-kiosk.conf
    sed -i -e "s/^User=kiosk$/User=$KIOSK_USER/" \
           -e "s/^Group=kiosk$/Group=$KIOSK_USER/" \
           -e "s|XAUTHORITY=/home/kiosk/.Xauthority|XAUTHORITY=/home/$KIOSK_USER/.Xauthority|" \
        /etc/systemd/system/kiosk-vnc.service
    ok "configs updated for user '$KIOSK_USER'"
fi

# =============================================================================
step 6 "Display manager & services"
# =============================================================================
# Another display manager enabled at the same time fights LightDM for the seat.
for dm in gdm3 gdm sddm; do
    if systemctl is-enabled "$dm.service" >/dev/null 2>&1; then
        systemctl disable "$dm.service" >/dev/null 2>&1 || true
        ok "disabled conflicting display manager: $dm (LightDM will own the seat)"
    fi
done

# LightDM only starts when boot reaches graphical.target. A fresh Debian
# minimal install defaults to multi-user.target — so lightdm can be enabled
# and STILL never start. This is the most common reason for "lightdm doesn't
# load", so make sure we get there.
CUR_DEFAULT="$(systemctl get-default 2>/dev/null || echo unknown)"
if [ "$CUR_DEFAULT" != "graphical.target" ]; then
    if systemctl set-default graphical.target >/dev/null 2>&1; then
        ok "boot target: $CUR_DEFAULT → graphical.target (LightDM will start at boot)"
    else
        warn "could not set default target — run manually: systemctl set-default graphical.target"
    fi
else
    ok "boot target already graphical.target"
fi

systemctl daemon-reload 2>/dev/null || true
for s in ssh cups lightdm kiosk-admin kiosk-provision \
         kiosk-scheduler kiosk-vnc; do
    if systemctl enable "$s" >/dev/null 2>&1; then
        ok "enabled $s"
    else
        warn "could not enable $s"
    fi
done
# Enable the crash-guard watchdog timer so services are health-checked and a
# stuck box self-heals (restart each failed service, then reboot after 3 tries).
if systemctl enable --now kiosk-watchdog.timer >/dev/null 2>&1; then
    ok "enabled kiosk-watchdog.timer"
else
    warn "could not enable kiosk-watchdog.timer"
fi
# Network + page-health guards: keep connectivity and the browser alive.
for t in kiosk-netguard.timer kiosk-pagehealth.timer; do
    if systemctl enable --now "$t" >/dev/null 2>&1; then
        ok "enabled $t"
    else
        warn "could not enable $t"
    fi
done
# --- boot speed: disable units that only delay the kiosk ---------------------
# NetworkManager-wait-online blocks boot ~6 s waiting for connectivity, but
# kiosk-launch.sh already runs its own network gate before launching Chromium —
# the unit is pure dead time on the critical path (lightdm waits for it).
# cloud-init is useless on a local kiosk and sits in systemd's sysinit chain.
for u in NetworkManager-wait-online.service \
         cloud-init-local.service cloud-init-main.service \
         cloud-config.service cloud-final.service cloud-init-network.service; do
    if systemctl is-enabled "$u" >/dev/null 2>&1; then
        systemctl disable --now "$u" >/dev/null 2>&1 || true
        ok "disabled $u (boot speedup)"
    fi
done

# SSH is the admin access path — start it now, don't wait for the next boot.
if systemctl enable --now ssh >/dev/null 2>&1; then
    ok "ssh enabled and started (admin access on :22)"
elif command -v sshd >/dev/null 2>&1; then
    warn "ssh present but could not start — check: journalctl -u ssh"
else
    warn "openssh-server not found; admin SSH unavailable"
fi
# Networking is left to whatever the base image / cloud-init already had
# working (dhcpcd on desktop/server images, or NetworkManager on cloud images).
# The installer deliberately does NOT swap network managers — enabling NM with no
# connection profile would leave a freshly booted device with no IP at all.
info "networking left untouched: base image/cloud-init keeps connectivity across reboot"

if [ -n "$KIOSK_HOSTNAME" ]; then
    hostnamectl set-hostname "$KIOSK_HOSTNAME" 2>/dev/null \
        || printf '%s\n' "$KIOSK_HOSTNAME" > /etc/hostname
    ok "hostname: $KIOSK_HOSTNAME"
fi

# Optional: pre-authenticate the self-update checker so it never silently
# reports “up to date” after hitting GitHub's anonymous 60/hour rate limit.
# Pass KIOSK_GITHUB_TOKEN=<pat> on the install command; the token is written to
# /etc/kiosk/github_token (mode 0600) and is NEVER stored in config.json or the
# repo. Leave it unset to configure the token later from the Updates tab instead.
if [ -n "$KIOSK_GITHUB_TOKEN" ]; then
    mkdir -p /etc/kiosk
    printf '%s\n' "$KIOSK_GITHUB_TOKEN" > /etc/kiosk/github_token
    chmod 600 /etc/kiosk/github_token
    ok "self-update: GitHub token installed (/etc/kiosk/github_token)"
else
    info "self-update: no token set — checks use anonymous access (rate-limited); set one in the Updates tab or re-run with KIOSK_GITHUB_TOKEN"
fi

# Validate the pieces LightDM needs at boot — a missing one means a black
# screen with no clue why. (lightdm has no self-test option, so check directly.)
if [ -r /etc/lightdm/lightdm.conf.d/10-kiosk.conf ]; then
    ok "LightDM kiosk config in place (/etc/lightdm/lightdm.conf.d/10-kiosk.conf)"
else
    err "LightDM kiosk config missing — autologin will not work"
fi
if [ -r /usr/share/xsessions/kiosk.desktop ]; then
    ok "session 'kiosk' registered for LightDM (/usr/share/xsessions/kiosk.desktop)"
else
    err "xsessions/kiosk.desktop missing — LightDM has no session to autologin into"
fi
dpkg -s lightdm-gtk-greeter >/dev/null 2>&1 \
    && ok "GTK greeter installed (visible fallback if autologin ever fails)" \
    || warn "lightdm-gtk-greeter missing — a failed autologin would show nothing"

# --- Boot / startup: left exactly as the base RPi install ---------------------
# We do NOT touch the kernel command line (cmdline.txt), initramfs, or add any
# boot splash/Plymouth. The box boots with the default Raspberry Pi startup and
# then LightDM autologs 'kiosk-auto' straight into the browser session. Leaving
# boot untouched avoids the Plymouth kernel-panic halts seen on earlier builds.
    ok "startup left as-is: no cmdline tuning, no splash, no Plymouth"

# =============================================================================
# Admin panel credential — known default so devices are never locked out
# =============================================================================
# The shipped config.json already contains a hashed DEFAULT admin password.
# We keep it (and print it once so it can be written down). If auth is empty/
# locked we install the same known default. A real CUSTOM password that was
# already set is left completely untouched — re-installs never clobber it.
# Set KIOSK_ADMIN_PW to override the default with your own password instead.
set_admin_auth() {
    python3 - <<'PY'
import json, os, hashlib
CFG = "/etc/kiosk/config.json"
ITERS = 100000  # must match PBKDF2_ITERATIONS in kiosk-admin.py
DEFAULT_SALT = "kiosk-default-salt-v1"
DEFAULT_PW = "kiosk"
def pw_hash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), ITERS).hex()
try:
    with open(CFG) as f:
        cfg = json.load(f)
except Exception:
    cfg = {}
auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
salt = str(auth.get("salt", "") or "")
h = str(auth.get("password_hash", "") or "")
default_pw = os.environ.get("KIOSK_ADMIN_PW", "").strip() or DEFAULT_PW
if not h or not salt:
    # Locked / no credential yet -> install the known default (or KIOSK_ADMIN_PW)
    cfg["auth"] = {"password_hash": pw_hash(default_pw, DEFAULT_SALT), "salt": DEFAULT_SALT}
    tmp = CFG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CFG)
    print(default_pw)          # plaintext — shown once so it can be written down
elif salt == DEFAULT_SALT:
    # Shipped default credential -> report it so it can be written down.
    print(default_pw)
else:
    # Real custom password already in place -> keep it, do not reveal/overwrite.
    print("")
PY
}
ADMIN_PW="$(set_admin_auth)"

# =============================================================================
step 7 "Done"
# =============================================================================
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
if [ "$ALREADY_INSTALLED" = 1 ]; then SUMMARY="Kiosk updated in place."; else SUMMARY="Kiosk installed successfully."; fi
echo
echo "=============================================================="
echo " $SUMMARY"
echo
if [ -n "$ADMIN_PW" ]; then
    echo "   Admin panel : http://${IP:-<host-ip>}:8080   (password: $ADMIN_PW — write it down)"
else
    echo "   Admin panel : http://${IP:-<host-ip>}:8080   (password already set — left unchanged)"
fi
echo "   Demo page   : shown in the browser after boot"
echo "   Remote view : http://${IP:-<host-ip>}:6080/vnc.html  (when enabled in Screen tab)"
echo "   Autologin   : user '$KIOSK_USER' -> fullscreen Chromium"
echo
echo "   Reboot now to enter kiosk mode, or: systemctl restart lightdm"
echo
echo "   Troubleshooting after reboot (SSH in):"
echo "     systemctl status lightdm                  # should be active (running)"
echo "     journalctl -u lightdm --no-pager | tail   # why it didn't start, if not"
echo "     If you see a login screen instead of the browser, autologin failed —"
echo "     read the journal above; the GTK greeter is installed as a fallback."
echo "=============================================================="
