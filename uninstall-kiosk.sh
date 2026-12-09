#!/bin/bash
# =============================================================================
# uninstall-kiosk.sh — remove the kiosk stack from a Debian system.
# Conservative by default: stops/disables services and removes kiosk files,
# but keeps packages and the autologin user unless you ask for those too.
#
# Usage:
#   sudo ./uninstall-kiosk.sh                  # services + kiosk files only
#   sudo ./uninstall-kiosk.sh --remove-packages # also purge installed packages
#   sudo ./uninstall-kiosk.sh --delete-user     # also delete the kiosk user
# =============================================================================
set -euo pipefail

REMOVE_PACKAGES=0
DELETE_USER=0
for arg in "$@"; do
    case "$arg" in
        --remove-packages) REMOVE_PACKAGES=1 ;;
        --delete-user)     DELETE_USER=1 ;;
        *) echo "unknown option: $arg (see header)" >&2; exit 1 ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: must run as root" >&2
    exit 1
fi

echo "==> stopping + disabling kiosk services"
for s in kiosk-vnc kiosk-scheduler kiosk-admin lightdm; do
    systemctl disable "$s" >/dev/null 2>&1 || true
    systemctl stop "$s" >/dev/null 2>&1 || true
done
# Guard timers (watchdog / network guard / page-health) — stop before removing units.
for t in kiosk-watchdog.timer kiosk-netguard.timer kiosk-pagehealth.timer; do
    systemctl disable --now "$t" >/dev/null 2>&1 || true
done
systemctl daemon-reload

echo "==> removing kiosk files"
rm -f /etc/systemd/system/kiosk-admin.service \
      /etc/systemd/system/kiosk-scheduler.service \
      /etc/systemd/system/kiosk-vnc.service \
      /etc/systemd/system/kiosk-watchdog.{service,timer} \
      /etc/systemd/system/kiosk-netguard.{service,timer} \
      /etc/systemd/system/kiosk-pagehealth.{service,timer} \
      /etc/lightdm/lightdm.conf.d/10-kiosk.conf \
      /usr/local/bin/kiosk-admin.py \
      /usr/local/bin/kiosk-launch.sh \
      /usr/local/bin/kiosk-session.sh \
      /usr/local/bin/kiosk-scheduler.py \
      /usr/local/bin/kiosk-vnc.sh \
      /usr/local/bin/kiosk-watchdog.py \
      /usr/local/bin/kiosk-netguard.sh \
      /usr/local/bin/kiosk-pagehealth.sh \
      /usr/share/xsessions/kiosk.desktop
rm -rf /etc/kiosk /usr/local/share/kiosk

if [ "$REMOVE_PACKAGES" = "1" ]; then
    echo "==> purging packages (this also removes chromium/thorium-browser, lightdm, cups...)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get purge -y openssh-server lightdm xorg xserver-xorg-core \
        xserver-xorg-input-libinput xinit x11-utils x11-xserver-utils dbus-x11 \
        scrot chromium thorium-browser cups cups-client cups-ipp-utils novnc x11vnc websockify \
        dhcpcd5 fonts-liberation 2>/dev/null || true
    apt-get autoremove -y --purge >/dev/null 2>&1 || true
fi

if [ "$DELETE_USER" = "1" ]; then
    if id kiosk >/dev/null 2>&1; then
        userdel -r kiosk 2>/dev/null || echo "WARNING: could not delete user kiosk" >&2
    fi
fi

echo "==> done. Reboot to fully leave kiosk mode."
