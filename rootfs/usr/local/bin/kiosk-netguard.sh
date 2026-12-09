#!/bin/bash
# kiosk-netguard — network stack watchdog for kiosk devices.
# Runs every 60 s via kiosk-netguard.timer (systemd, as root).
#
# Health = a default route exists AND the configured home host resolves via DNS.
# Escalation ladder:
#   3 consecutive failures (~3 min)          -> restart NetworkManager (+ flush caches)
#   every further 5th failure                -> restart NetworkManager again
#   10 consecutive failures (~10 min)        -> reboot the device
#
# This is the guard for the "Arrival incident" (2026-12-09): WiFi stayed
# associated but the IPv4/DHCP stack died, leaving the kiosk on the offline
# dino page for hours with no automatic recovery.
set -u
STATE=/run/kiosk-netguard.state
LOGTAG=kiosk-netguard

fails=0
[ -f "$STATE" ] && fails=$(tr -dc '0-9' < "$STATE")
[ -z "${fails:-}" ] && fails=0

host=$(python3 -c 'import json,urllib.parse as u;print(u.urlparse((json.load(open("/etc/kiosk/config.json")).get("kiosk") or {}).get("url","")).hostname or "")' 2>/dev/null)
[ -z "${host:-}" ] && host=www.mymocore.com

healthy=1
ip route show default | grep -q '^default' || healthy=0
if [ "$healthy" = 1 ]; then
    timeout 8 getent hosts "$host" >/dev/null 2>&1 || healthy=0
fi

if [ "$healthy" = 1 ]; then
    if [ "$fails" != 0 ]; then
        logger -t "$LOGTAG" "network recovered after $fails failed check(s)"
    fi
    echo 0 > "$STATE"
    exit 0
fi

fails=$((fails + 1))
echo "$fails" > "$STATE"
logger -t "$LOGTAG" "network check FAILED ($fails) — no default route or DNS for '$host'"

if [ "$fails" -eq 3 ] || { [ "$fails" -gt 3 ] && [ $((fails % 5)) -eq 0 ]; }; then
    logger -t "$LOGTAG" "restarting NetworkManager (failure #$fails)"
    systemctl restart NetworkManager.service
fi

if [ "$fails" -ge 10 ]; then
    logger -t "$LOGTAG" -p kern.crit "network dead for ~$fails min — rebooting device"
    sync
    sleep 2
    systemctl reboot
fi