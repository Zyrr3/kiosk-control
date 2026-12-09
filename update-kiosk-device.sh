#!/bin/bash
# Update an already-installed kiosk device over SSH from the latest GitHub content.
# Refreshes the overlay (notably kiosk-launch.sh — the Chromium profile-lock fix)
# by re-running install-kiosk.sh, which detects the existing install and only
# refreshes changed files (backing up the old ones). Then restarts Chromium so
# the new launcher runs and clears any stale profile lock.
#
# Usage:  ./update-kiosk-device.sh <host> [user]
#   e.g.  ./update-kiosk-device.sh 192.168.1.39 kiosk
# Auth:   SSH uses key auth by default (place your key in ~/.ssh or an agent).
#         KIOSK_PW is the device login/sudo password, required for the sudo steps.
set -euo pipefail

HOST="${1:-}"
USER="${2:-kiosk}"
[ -n "$HOST" ] || { echo "usage: $0 <host> [user]"; exit 2; }

C_OK=$'\033[0;32m'; C_ERR=$'\033[0;31m'; C_DIM=$'\033[0;36m'; C_RST=$'\033[0m'
say()  { printf '  %s✓%s %s\n' "$C_OK" "$C_RST" "$*"; }
warn() { printf '  %s!%s %s\n' "$C_DIM" "$C_RST" "$*"; }
die()  { printf '  %s✗%s %s\n' "$C_ERR" "$C_RST" "$*" >&2; exit 1; }

# --- derive owner/repo from the git remote so this tracks your repo ----------
REMOTE="$(git -C "$(pwd)" remote get-url origin 2>/dev/null || true)"
[ -n "$REMOTE" ] || die "no 'origin' remote found — run this from the kiosk repo"
# Strip any auth token (user@ / token@) and scheme, then take the last two path
# segments as owner/repo. Robust whether or not a PAT is embedded in the URL.
NOREMOTE="${REMOTE##*@}"; NOREMOTE="${NOREMOTE#https://}"; NOREMOTE="${NOREMOTE#http://}"; NOREMOTE="${NOREMOTE%.git}"
OWNER="${NOREMOTE%/*}"; OWNER="${OWNER##*/}"
REPO="${NOREMOTE##*/}"
ZIP_URL="https://github.com/${OWNER}/${REPO}/archive/refs/heads/main.zip"

# --- prerequisites -----------------------------------------------------------
command -v ssh  >/dev/null 2>&1 || die "ssh not found"
command -v scp  >/dev/null 2>&1 || die "scp not found"
# SSH/scp use key auth by default (add your key to ~/.ssh or an ssh agent).
# KIOSK_PW is the device login/sudo password — needed because the installer
# writes root-owned files and Chromium runs as kiosk-auto, so both need sudo.
: "${KIOSK_PW:?set KIOSK_PW to the device login/sudo password before running}"
# Deploy key (override with KIOSK_KEY). ssh has no default identity here, so we
# must point it at the shared update key explicitly.
KIOSK_KEY="${KIOSK_KEY:-$HOME/.ssh/kiosk_update}"
[ -f "$KIOSK_KEY" ] || die "deploy key not found at $KIOSK_KEY (set KIOSK_KEY to your private key)"
SSH() { ssh -i "$KIOSK_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$USER@$HOST" "$@"; }
SCP() { scp -i "$KIOSK_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$@"; }
# Run a command as root ON THE REMOTE device. On some installs the 'kiosk' user
# is NOT in the sudo group, so `sudo` fails with "not in the sudoers file".
# util-linux su reads its password from stdin when stdin is not a tty, so we go
# through su (password via KIOSK_PW). Output streams back over SSH so installer
# progress is visible. Commands must not contain single quotes (ours don't).
rroot() {
    local cmd="$1"
    # Authenticate as root on the remote. Devices differ: some have 'kiosk' in the
    # sudo group (use `sudo -S`, e.g. .41); others rely on the shared root password
    # via su (e.g. .51). Pipe the password twice so whichever method runs gets it;
    # su is tried first, falling back to sudo. Login shell (-l) keeps /usr/sbin in
    # PATH so the installer doesn't falsely report lightdm/sshd as missing.
    SSH "printf '%s\n%s\n' '$KIOSK_PW' '$KIOSK_PW' | (su -l -s /bin/bash -c '$cmd' 2>/dev/null && echo __ROOT_OK__ || sudo -S bash -c '$cmd')"
}

# --- connectivity ------------------------------------------------------------
if ! SSH true >/dev/null 2>&1; then
    die "cannot reach $HOST as $USER@$HOST over SSH (check VPN / that we are on the work LAN)"
fi
say "reached $HOST"

# --- fetch latest content ----------------------------------------------------
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
ZIP="$TMP/main.zip"
say "downloading latest from $ZIP_URL"
curl -LsSf "$ZIP_URL" -o "$ZIP" || die "download failed (check network / repo reachability)"
say "extracting archive"
if command -v unzip >/dev/null 2>&1; then
    unzip -qo "$ZIP" -d "$TMP" || die "extraction failed (corrupt download?)"
elif command -v python >/dev/null 2>&1 && python -c 'import zipfile' >/dev/null 2>&1; then
    # Fallback for Git Bash installs without unzip: use Python's stdlib.
    python - "$ZIP" "$TMP" <<'PYEOF' || die "extraction failed (corrupt download?)"
import sys, zipfile
zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])
PYEOF
elif command -v powershell >/dev/null 2>&1; then
    # Last resort: Windows PowerShell Expand-Archive.
    WIN_ZIP="$(cygpath -w "$ZIP" 2>/dev/null || echo "$ZIP")"
    WIN_TMP="$(cygpath -w "$TMP" 2>/dev/null || echo "$TMP")"
    powershell -NoProfile -Command "Expand-Archive -Force '$WIN_ZIP' '$WIN_TMP'" || die "extraction failed (corrupt download?)"
else
    die "no unzip, python or powershell available — cannot extract the downloaded archive"
fi
shopt -s nullglob
dirs=("$TMP"/*/)
[ "${#dirs[@]}" -ge 1 ] || die "archive contained no top-level folder"
SRC="${dirs[0]}"; SRC="${SRC%/}"
[ -f "$SRC/install-kiosk.sh" ] || die "install-kiosk.sh not found in downloaded archive"
# scp -r copies the source dir INTO the destination, so on the remote it lands at
# $REM/<this-name>/. Remember the name to locate files there afterwards.
SRC_BASE="$(basename "$SRC")"
say "downloaded; installer + rootfs ready"

# --- push to device ----------------------------------------------------------
REM="/tmp/kiosk-update-$$"
say "uploading to $HOST:$REM"
SSH "mkdir -p '$REM'" || die "could not create remote dir $REM"
# -r + trailing slash copies the folder's contents (install-kiosk.sh, rootfs/) into $REM.
SCP -r "$SRC/" "$USER@$HOST:$REM/" || die "upload failed"

say "running installer (refreshes changed overlay files, e.g. kiosk-launch.sh; needs root)"
# Run as root via su (kiosk may lack sudo). install-kiosk.sh resolves its own dir
# via BASH_SOURCE, so the absolute path works from any CWD. Output streams back.
rroot "bash $REM/$SRC_BASE/install-kiosk.sh" || warn "installer returned non-zero — review the output above"

# --- restart the browser so the new launcher takes effect --------------------
# The installer refreshes kiosk-launch.sh (which now clears Chromium's stale
# singleton/profile locks before launch). Relaunch via LightDM — the documented
# mechanism — so the fixed launcher runs and any stuck/stale-lock Chromium is
# replaced. sshd stays up (separate service), so this SSH session survives.
say "restarting LightDM so the fixed launcher runs and clears any stale Chromium profile lock (needs root)"
rroot "systemctl restart lightdm >/dev/null 2>&1; echo lightdm-restart-done" || warn "lightdm restart returned non-zero — review above"

# Give the session a moment to relaunch the browser, then report status.
say "waiting for the browser to come back on the fixed launcher..."
for _ in $(seq 1 30); do
    if SSH "pgrep -xE 'chromium|thorium' >/dev/null 2>&1"; then say "The browser is running again on $HOST"; break; fi
    sleep 2
done
SSH "rm -rf '$REM'" >/dev/null 2>&1 || true
say "done — $HOST updated to the latest content"
warn "if the display did not come back, a physical reboot clears any remaining stale lock"
