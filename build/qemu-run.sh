#!/bin/bash
# Boot the kiosk image in QEMU (Raspberry Pi 3B machine).
#
# Notes for this environment:
# - KVM is NOT usable here ("invalid accelerator kvm") -> TCG emulation.
#   Expect a slow boot (~1-3 min) and sluggish Chromium; that's normal.
# - The raspi3b machine boots the kernel directly (-kernel); it does not run
#   start.elf firmware, so config.txt/cmdline.txt in the image are only used
#   on real hardware. The -append line below is the QEMU equivalent of our
#   cmdline.txt (console=ttyAMA0 works with this machine's UART).
# - SD card: -sd <image> (plain filename; the option is "-sd", NOT "-sdcard"),
#   and the image size must be a power of two -> make-image.sh uses 4G.
# - No PCI bus on this board, so networking goes through USB (-device usb-net).
#
# Interfaces:
# - GTK window shows the kiosk display (WSLg renders it on Windows)
# - serial console: telnet localhost 4555   (login: kiosk / no password)
#   (port 4556 is a second UART, for diagnostics if the console lands there)
# - QEMU monitor: telnet localhost 4557
# - admin panel forwarded to host port 8080
set -euo pipefail
cd "$(dirname "$0")/.."

FW=/usr/lib/raspberrypi/firmware
IMG=${1:-out/kiosk.img}
[ -f "$IMG" ] || { echo "image not found: $IMG (run make-image.sh first)"; exit 1; }
[ -f "$FW/kernel8.img" ] || { echo "missing kernel — firmware package not installed?"; exit 1; }

# Dual console note: QEMU's raspi3b registers the PL011 as ttyAMA1 (aux UART
# probe fails there); real hardware uses ttyAMA0. Both gettys are enabled in
# the image, so whichever device exists gets a login prompt.
exec qemu-system-aarch64 \
    -M raspi3b \
    -m 1024 \
    -smp 4 \
    -kernel "$FW/kernel8.img" \
    -dtb out/dtb/bcm2710-rpi-3-b.dtb \
    -append "console=ttyAMA0,115200 console=ttyAMA1,115200 root=/dev/mmcblk0p2 rootwait rw" \
    -sd "$IMG" \
    -device usb-kbd \
    -device usb-tablet \
    -netdev user,id=net0,hostfwd=tcp::8080-:8080 \
    -device usb-net,netdev=net0 \
    -serial telnet:127.0.0.1:4555,server,nowait \
    -serial telnet:127.0.0.1:4556,server,nowait \
    -monitor telnet:127.0.0.1:4557,server,nowait \
    -display gtk \
    -name kiosk
