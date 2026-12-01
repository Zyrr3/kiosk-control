#!/usr/bin/env bash
#
# reset-kiosk-auth.sh — recover a locked-out KIOSK CONTROL admin panel.
#
# When /etc/kiosk/config.json has empty/locked auth, NO password can log in
# (check_password() rejects everything). This writes the known default
# credential and restarts the admin service so you can sign in again.
#
# It REFUSES to overwrite an auth block that already holds a real hash, so it
# never clobbers a working / custom password — only a locked/empty one.
#
# Recovered default password: kiosk-admin   (CHANGE IT AFTER FIRST LOGIN)
#
set -euo pipefail

CFG="${1:-/etc/kiosk/config.json}"
SERVICE="kiosk-admin"

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: must run as root. Try: sudo bash reset-kiosk-auth.sh" >&2
    exit 1
fi

python3 - "$CFG" <<'PY'
import json, sys, hashlib, os
cfg_path = sys.argv[1]
ITERS = 100000
DEFAULT_PW = "kiosk-admin"
DEFAULT_SALT = "kiosk-default-salt-v1"
def pw_hash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), ITERS).hex()
try:
    with open(cfg_path) as f:
        cfg = json.load(f)
except Exception as e:
    print(f"ERROR: could not read {cfg_path}: {e}", file=sys.stderr)
    sys.exit(1)
auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
h = str(auth.get("password_hash", "") or "")
salt = str(auth.get("salt", "") or "")
if not h or not salt:
    cfg.setdefault("auth", {})["password_hash"] = pw_hash(DEFAULT_PW, DEFAULT_SALT)
    cfg["auth"]["salt"] = DEFAULT_SALT
    tmp = cfg_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, cfg_path)
    print(f"OK: wrote default credential to {cfg_path}")
    print(f"     recovered password: {DEFAULT_PW}  (change it after first login)")
else:
    print("REFUSING: auth already holds a real credential. This script only resets "
          "a locked/empty auth block.", file=sys.stderr)
    print("Forgot your custom password? Reset the hash yourself in config.json, or "
          "re-flash the device.", file=sys.stderr)
    sys.exit(2)
PY

echo "Restarting ${SERVICE} ..."
if systemctl restart "$SERVICE"; then
    if systemctl is-active --quiet "$SERVICE"; then
        echo "OK: ${SERVICE} is active — try logging in now (password: kiosk-admin)."
    else
        echo "ERROR: ${SERVICE} did not come back. Check: journalctl -u ${SERVICE} -n 40" >&2
        exit 1
    fi
else
    echo "ERROR: could not restart ${SERVICE}. Check: journalctl -u ${SERVICE} -n 40" >&2
    exit 1
fi
