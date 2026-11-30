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
#                       enable all units, validate the LightDM config, and set
#                       up the branded boot splash (Plymouth) so power-on shows
#                       the kiosk screen instead of kernel console text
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

# --- output helpers ---------------------------------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_STEP=$'\033[1;36m'; C_OK=$'\033[1;32m'; C_WARN=$'\033[1;33m'
    C_ERR=$'\033[1;31m';  C_DIM=$'\033[2m';   C_RST=$'\033[0m'
else
    C_STEP=""; C_OK=""; C_WARN=""; C_ERR=""; C_DIM=""; C_RST=""
fi

ok()   { printf '  %s✓%s %s\n' "$C_OK" "$C_RST" "$*"; }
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
# network-manager + wpasupplicant are the kiosk's networking stack (Wi-Fi and
# wired, managed from the admin panel), so they are always installed.
# lightdm-gtk-greeter is a deliberate fallback: if autologin ever fails you get
# a visible login screen instead of an unexplained black box.
# openbox is a tiny window manager: the kiosk session has no desktop, and
# without one Chromium's --kiosk fullscreen request is ignored — the browser
# opens as a half-size window instead of filling the screen.
# unclutter: hides the mouse pointer after 30 s of inactivity (kiosk sessions
# must not show a cursor sitting on screen).
# plymouth + plymouth-themes: the branded boot splash, shown from power-on until
# LightDM takes over. Debian's lightdm.service quits Plymouth itself when the
# session starts (its unit carries OnFailure=plymouth-quit.service), so no extra
# trigger is needed — and because the real package provides that unit, we must
# NOT ship our own stub of it in /etc (that would shadow the package unit).
PKGS='openssh-server lightdm lightdm-gtk-greeter xorg xserver-xorg-core xserver-xorg-input-libinput xinit x11-utils x11-xserver-utils dbus-x11 scrot chromium openbox unclutter plymouth plymouth-themes cups cups-client cups-ipp-utils novnc x11vnc websockify network-manager wpasupplicant iw python3 curl ca-certificates fonts-liberation iproute2'

MISSING=""
for p in $PKGS; do
    dpkg -s "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"
done

if [ -z "$MISSING" ]; then
    ok "all $(echo $PKGS | wc -w) required packages already present — nothing to install"
else
    COUNT=$(echo $MISSING | wc -w)
    printf '  %sinstalling %d package(s):%s%s\n' "$C_DIM" "$COUNT" "$C_RST" "$MISSING"

    # Live progress (terminal only), TWO phases — download ("Get:" lines) then
    # install ("Unpacking" lines). apt runs in the background while a watcher
    # redraws the bar EVERY SECOND with an elapsed-seconds counter, so even if
    # one package sits on a slow mirror for minutes you can see it is still
    # working — the clock never stops. The total comes from a dry-run
    # simulation first; error/warning/summary lines are shown afterwards.
    redraw_progress() { # <logfile> <total> <elapsed_s>
        local f="$1" total="${2:-0}" t="$3" dl inst phase n pct i b
        dl=$(grep -cE '^Get:' "$f" 2>/dev/null || true)
        inst=$(grep -cE '^Unpacking ' "$f" 2>/dev/null || true)
        if [ "${inst:-0}" -gt 0 ]; then phase="install"; n="$inst"
        else                            phase="download"; n="${dl:-0}"
        fi
        [ "${n:-0}" -gt "$total" ] && total="$n"
        pct=$(( (10 * ${n:-0} + (total > 0 ? total / 2 : 0)) / (total > 0 ? total : 1) ))
        b=""
        for ((i = 0; i < 10; i++)); do
            if [ "$i" -lt "$pct" ]; then b="$b#"; else b="$b-"; fi
        done
        printf '\r    [%s] %s %3d/%-4d %ss' "$b" "$phase" "${n:-0}" "$total" "$t"
    }

    install_with_progress() {
        local pkgs="$*" total tmp pid t rc
        if [ ! -t 1 ] || [ -n "${NO_COLOR:-}" ]; then
            printf '  %s…%s installing packages\n' "$C_DIM" "$C_RST"
            apt-get install -y --no-install-recommends $pkgs \
                | grep -vE '^(Selecting previously unselected package|Preparing to unpack)'
            return $?
        fi
        total=$(apt-get -s install -y --no-install-recommends $pkgs 2>/dev/null \
                    | grep -cE '^Inst ' || true)
        tmp="$(mktemp)"
        ( apt-get install -y --no-install-recommends $pkgs >"$tmp" 2>&1 ) &
        pid=$!
        t=0
        while kill -0 "$pid" 2>/dev/null; do
            sleep 1
            t=$((t + 1))
            redraw_progress "$tmp" "${total:-0}" "$t"
        done
        wait "$pid"; rc=$?
        redraw_progress "$tmp" "${total:-0}" "$t"   # final state, then clear
        printf '\r\033[2K'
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

# =============================================================================
step 3 "Sanity check — required binaries"
# =============================================================================
MISSING_BIN=""
for b in chromium openbox unclutter lpstat nmcli xrandr xdpyinfo lightdm x11vnc websockify sshd; do
    command -v "$b" >/dev/null 2>&1 || MISSING_BIN="$MISSING_BIN $b"
done
# novnc is a file package (no binary) — check its web client instead.
[ -f /usr/share/novnc/vnc.html ] || MISSING_BIN="$MISSING_BIN novnc-web-client"
if [ -n "$MISSING_BIN" ]; then
    warn "expected components still missing after install:$MISSING_BIN"
else
    ok "all required binaries present (chromium, openbox, unclutter, lightdm, xrandr, xdpyinfo, x11vnc, websockify, sshd, lpstat, nmcli) + noVNC web client"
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
install_file etc/systemd/system/kiosk-admin.service
install_file etc/systemd/system/kiosk-scheduler.service
install_file etc/systemd/system/kiosk-vnc.service
install_file etc/systemd/system/kiosk-provision.service
# SD-card friendly: cap journald so the system stops accumulating gigabytes
# of logs (flash wear). Chromium is also launched with --disable-logging.
install_file etc/systemd/journald.conf.d/kiosk.conf
# Silence boot-time noise: cups-filters asks for printer kernel modules that
# modern kernels don't have (3 "Failed to find module" errors per boot) — an
# empty shadow file stops systemd-modules-load from requesting them.
install_file etc/modules-load.d/cups-filters.conf
install_file usr/local/bin/kiosk-admin.py
install_file usr/local/bin/kiosk-provision.py
install_file usr/local/bin/kiosk-launch.sh
install_file usr/local/bin/kiosk-session.sh
install_file usr/local/bin/kiosk-scheduler.py
install_file usr/local/bin/kiosk-vnc.sh
install_file usr/local/share/kiosk/admin.html
install_file usr/local/share/kiosk/demo.html
install_file usr/local/share/kiosk/boot-image.png preserve
install_file usr/local/share/kiosk/splash.png
install_file usr/local/share/kiosk/fonts/inter.woff2
install_file usr/local/share/kiosk/fonts/inter-tight.woff2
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
for s in ssh cups lightdm NetworkManager kiosk-admin kiosk-provision \
         kiosk-scheduler kiosk-vnc; do
    if systemctl enable "$s" >/dev/null 2>&1; then
        ok "enabled $s"
    else
        warn "could not enable $s"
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
# The legacy DHCP client would fight NetworkManager over the wired interface.
systemctl disable dhcpcd5.service ifupdown.service 2>/dev/null || true

if [ -n "$KIOSK_HOSTNAME" ]; then
    hostnamectl set-hostname "$KIOSK_HOSTNAME" 2>/dev/null \
        || printf '%s\n' "$KIOSK_HOSTNAME" > /etc/hostname
    ok "hostname: $KIOSK_HOSTNAME"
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

# --- Boot splash (Plymouth) --------------------------------------------------
# Without this, kernel boot text flashes on the display before LightDM starts.
# With it: power-on -> branded splash until the kiosk session takes over.
dpkg -s plymouth >/dev/null 2>&1 || warn "plymouth not installed — skipping boot splash setup"
if dpkg -s plymouth >/dev/null 2>&1; then
    install_file usr/share/plymouth/themes/kiosk/kiosk.plymouth
    # The theme renders our full-screen splash as its background (two-step
    # module, ScaleBackgroundImage=true). Reuse the same PNG we already ship —
    # one image, two jobs.
    cp "$OVERLAY/usr/local/share/kiosk/splash.png" \
       /usr/share/plymouth/themes/kiosk/background.png
    # Write the Plymouth default-theme config directly. This build reads its theme
    # from /etc/ptymouth/ptymouthd.conf (a plymouth package conffile); the upstream
    # 'plymouth-set-default-theme' tool is unreliable on some images, so we write
    # the file deterministically and run the tool as a secondary step.
    mkdir -p /etc/ptymouth
    printf '[Daemon]\nTheme=kiosk\n' > /etc/ptymouth/ptymouthd.conf
    command -v plymouth-set-default-theme >/dev/null 2>&1 \
        && plymouth-set-default-theme kiosk >/dev/null 2>&1 || true
    ok "boot splash theme set to 'kiosk' (branded screen from power-on)"

    # Kernel command line tuning for a headless kiosk display:
    #   * drop 'console=tty1'  -> kernel/console text never reaches the screen
    #     (serial0 stays, so SSH/serial debug still works); this is what stops the
    #     cyan boot text flashing on the display.
    #   * ensure 'quiet splash' -> suppresses remaining log spam and lets Plymouth
    #     show the branded boot image from power-on until the session takes over.
    # cmdline.txt is NUL/newline separated; normalize to one token per line so the
    # RPi firmware converts newlines back to NULs at boot. Idempotent: safe to run
    # on an already-tuned system.
    CMDLINE=""
    for c in /boot/firmware/cmdline.txt /boot/cmdline.txt; do
        [ -f "$c" ] && { CMDLINE="$c"; break; }
    done
    if [ -z "$CMDLINE" ]; then
        warn "no cmdline.txt found (not a bare-metal Pi?) — skipping boot console tuning"
    else
        # Split every separator (NUL/space/tab) onto its own line so each kernel
        # arg is one token; drop the display console, then add quiet/splash only if
        # a matching token is not already present (idempotent).
        NEW="$(tr '\0' '\n' < "$CMDLINE" | tr ' \t' '\n\n' | sed 's/[[:space:]]*$//' | grep -vE '^console=tty1$' | grep -v '^$')"
        printf '%s\n' "$NEW" | grep -qx 'splash' || NEW="$NEW"$'\n''splash'
        printf '%s\n' "$NEW" | grep -qx 'quiet'  || NEW="$NEW"$'\n''quiet'
        printf '%s\n' "$NEW" > "$CMDLINE.tmp" && mv "$CMDLINE.tmp" "$CMDLINE"
        ok "cmdline tuned: dropped console=tty1, ensured quiet splash (no boot text on display)"
    fi

    if command -v update-initramfs >/dev/null 2>&1; then
        heartbeat "rebuilding initramfs (Plymouth hook)" -- update-initramfs -u
        ok "initramfs rebuilt — the splash will appear at next boot"
    else
        warn "update-initramfs not found — run it manually after install"
    fi
fi

# =============================================================================
step 7 "Done"
# =============================================================================
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
if [ "$ALREADY_INSTALLED" = 1 ]; then SUMMARY="Kiosk updated in place."; else SUMMARY="Kiosk installed successfully."; fi
echo
echo "=============================================================="
echo " $SUMMARY"
echo
echo "   Admin panel : http://${IP:-<host-ip>}:8080   (password: kiosk)"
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
