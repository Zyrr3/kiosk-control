#!/bin/bash
# Kiosk session — launched by LightDM autologin as user "kiosk".
# Keeps the browser alive: if it exits/crashes, relaunch after a short delay.
# Crash-loop guard (from linux-kiosk-setup skill): 5 restarts within 300 s
# triggers a 30 s cooldown before trying again.

export DISPLAY=:0
export XAUTHORITY="$HOME/.Xauthority"

MAX_RESTARTS=5
WINDOW=300
COOLDOWN=30
RELAUNCH_DELAY=3

declare -a restarts=()

wait_for_x() {
    local i
    for i in $(seq 1 90); do
        xdpyinfo >/dev/null 2>&1 && return 0
        sleep 1
    done
    echo "kiosk-session: X server never came up" >&2
    return 1
}

wait_for_x || exit 1

# A window manager is REQUIRED before Chromium starts: without one the
# --kiosk fullscreen request is ignored and the browser opens as a half-size
# window on the left of the screen. openbox also paints the boot image onto
# the X root window, so there is no black flash until Chromium takes over.
start_openbox() {
    command -v openbox >/dev/null 2>&1 || {
        echo "kiosk-session: openbox not installed — browser will NOT be fullscreen" >&2
        return 1
    }
    pgrep -x openbox >/dev/null 2>&1 && return 0
    local rc="$HOME/.openbox-kiosk-rc.xml" img="splash.png" i
    [ -f /usr/local/share/kiosk/boot-image.png ] && img="boot-image.png"
    cat > "$rc" <<EOF
<openbox_config>
  <resistance>all</resistance>
  <focusnewwindows>yes</focusnewwindows>
  <contextmenuhideonmousemotion>yes</contextmenuhideonmousemotion>
  <background placement="center" type="image">
    <directory>/usr/local/share/kiosk</directory>
    <filename>$img</filename>
  </background>
</openbox_config>
EOF
    # NOTE: this openbox build takes --config-file, not -c.
    openbox --config-file "$rc" >/dev/null 2>&1 &
    for i in $(seq 1 10); do
        pgrep -x openbox >/dev/null 2>&1 && return 0
        sleep 0.5
    done
    echo "kiosk-session: WARNING — openbox failed to start; Chromium may not go fullscreen" >&2
    return 1
}

# hide the mouse pointer after 30 s of inactivity (reappears on movement)
if command -v unclutter >/dev/null 2>&1 && ! pgrep -x unclutter >/dev/null 2>&1; then
    unclutter -idle 30 >/dev/null 2>&1 &
fi

# keep the screen awake — a kiosk must not blank or suspend on its own.
# Re-assert no-blanking every 60 s, but NEVER wake a display that is
# intentionally OFF (Power tab "Turn Display OFF" or a scheduled off window):
# those stay off until the admin panel / scheduler turns them back on.
xset s off 2>/dev/null
xset -dpms 2>/dev/null
( while :; do sleep 60
    xset q 2>/dev/null | grep -qi "monitor is off" || { xset s off 2>/dev/null; xset -dpms 2>/dev/null; }
  done ) &
KEEPALIVE_PID=$!
trap 'kill "$KEEPALIVE_PID" 2>/dev/null' EXIT

while true; do
    # Respect the browser on/off switch from the admin panel (System Status).
    if [ "$(python3 - <<'PYEOF' 2>/dev/null
import json
try:
    c = json.load(open("/etc/kiosk/config.json"))
except Exception:
    c = {}
print("1" if c.get("kiosk", {}).get("enabled", True) else "0")
PYEOF
)" != "1" ]; then
        sleep 5
        continue
    fi

    now=$(date +%s)
    # prune restart timestamps outside the sliding window
    keep=()
    for t in "${restarts[@]}"; do
        [ $((now - t)) -lt "$WINDOW" ] && keep+=("$t")
    done
    restarts=("${keep[@]}")

    if [ "${#restarts[@]}" -ge "$MAX_RESTARTS" ]; then
        echo "kiosk-session: crash loop detected (${#restarts[@]} restarts in ${WINDOW}s); cooling down ${COOLDOWN}s" >&2
        sleep "$COOLDOWN"
        restarts=()
    fi

    # Make sure the WM is alive before every launch (it can die later).
    start_openbox || true

    /usr/local/bin/kiosk-launch.sh
    rc=$?
    echo "kiosk-session: browser exited (rc=$rc), relaunching in ${RELAUNCH_DELAY}s" >&2
    restarts+=("$(date +%s)")
    sleep "$RELAUNCH_DELAY"
done
