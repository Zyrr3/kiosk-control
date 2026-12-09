#!/bin/bash
# kiosk-pagehealth — frozen-browser watchdog for kiosk devices.
# Runs every 2 min via kiosk-pagehealth.timer (systemd, as root).
#
# Chromium/Thorium is launched with --remote-debugging-port=9222 (localhost).
# A healthy browser answers CDP /json/version and lists at least one "page"
# target. If the process tree exists but CDP is unresponsive or has zero page
# targets for 3 consecutive checks (~6 min), the browser processes are killed;
# kiosk-session.sh relaunches them within seconds (crash-loop guard included).
set -u
STATE=/run/kiosk-pagehealth.state
LOGTAG=kiosk-pagehealth
CDP=http://127.0.0.1:9222
[ -f "$STATE" ] || echo 0 > "$STATE"

if ! pgrep -f 'chromium|thorium' >/dev/null 2>&1; then
    # Browser not running at all — that is kiosk-session.sh's job to fix.
    echo 0 > "$STATE"
    exit 0
fi

ver=$(timeout 5 curl -sf "$CDP/json/version" 2>/dev/null | head -c 60)
pages=$(timeout 5 curl -sf "$CDP/json/list" 2>/dev/null | grep -c '"type": *"page"' || true)

if [ -n "${ver:-}" ] && [ "${pages:-0}" -ge 1 ]; then
    prev=$(cat "$STATE" 2>/dev/null || echo 0)
    if [ "$prev" != "0" ]; then
        logger -t "$LOGTAG" "browser responsive again"
    fi
    echo 0 > "$STATE"
    exit 0
fi

fails=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$STATE"
logger -t "$LOGTAG" "browser health check FAILED ($fails/3): cdp='${ver:-unreachable}' pages=${pages:-?}"

if [ "$fails" -ge 3 ]; then
    logger -t "$LOGTAG" "browser unresponsive — killing processes for clean relaunch"
    pkill -TERM -f 'chromium|thorium' 2>/dev/null
    sleep 5
    pkill -KILL -f 'chromium|thorium' 2>/dev/null
    echo 0 > "$STATE"
fi