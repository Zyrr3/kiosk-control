#!/bin/bash
# Screen sharing for the admin panel "Screen" tab:
#   x11vnc    -> RFB on :5900 (localhost only)
#   websockify-> WebSocket bridge on :6080, serving the noVNC client UI
set -u

export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"

# Wait for the LightDM/X session before starting x11vnc. If it starts too
# early it exits immediately while websockify keeps serving :6080 — noVNC
# then shows "failed to connect" even though systemd reports us healthy.
i=0
until xdpyinfo >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 90 ]; then
        echo "kiosk-vnc: X server never came up" >&2
        exit 1
    fi
    sleep 1
done

x11vnc -forever -shared -noxdamage -rfbport 5900 -localhost &
XPID=$!
# Optional view password: if /etc/kiosk/vnc.token is set, require it to view the
# screen over :6080; if blank/absent, leave the viewer open (current behavior).
VNC_TOKEN_FILE=/etc/kiosk/vnc.token
if [ -s "$VNC_TOKEN_FILE" ]; then
    echo "kiosk-vnc: view requires the set password (gated)"
    websockify --write-token-auth-file "$VNC_TOKEN_FILE" 6080 localhost:5900 &
else
    echo "kiosk-vnc: view is open on :6080 (no password set)"
    websockify --web /usr/share/novnc 6080 localhost:5900 &
fi
WPID=$!

# If either process dies, exit non-zero so systemd restarts the whole pair.
wait -n "$XPID" "$WPID"
rc=$?
kill "$XPID" "$WPID" 2>/dev/null
wait "$XPID" "$WPID" 2>/dev/null
exit $((rc == 0 ? 1 : rc))
