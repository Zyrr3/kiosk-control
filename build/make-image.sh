#!/bin/bash
# Assemble out/kiosk.img — a raw SD image: MBR, p1 FAT32 (boot firmware),
# p2 ext4 (rootfs). Run as root in WSL.
set -euo pipefail
cd "$(dirname "$0")/.."

# Default to the WSL-NATIVE build tree: drvfs copies (\mnt/...) cannot hold
# Unix permissions, so an image assembled from one ships 0777 ssh keys and
# world-writable systemd units — sshd then refuses to start.
ROOTFS=${1:-$HOME/kioskbuild/rootfs}
IMG=${2:-out/kiosk.img}
case "$ROOTFS" in
    /mnt/*) echo "FATAL: $ROOTFS is on drvfs (permissions would be destroyed); use the native tree at $HOME/kioskbuild/rootfs"; exit 1 ;;
esac
# QEMU's raspi SD card requires a power-of-2 size ("SD card size has to be
# a power of 2, e.g. 4 GiB") — 4G works both in QEMU and on real hardware.
SIZE=4G
FW=/usr/lib/raspberrypi/firmware
WORK=out/mnt
LOOP=""

cleanup() {
    umount "$WORK/boot" 2>/dev/null || true
    umount "$WORK/root" 2>/dev/null || true
    [ -n "${LOOP:-}" ] && losetup -d "$LOOP" 2>/dev/null || true
}
trap cleanup EXIT

[ -f "$FW/bootcode.bin" ] || { echo "missing firmware — run build-rootfs.sh first"; exit 1; }
[ -d "$ROOTFS/etc" ]      || { echo "rootfs not built — run build-rootfs.sh first"; exit 1; }

rm -f "$IMG"
truncate -s $SIZE "$IMG"

echo "==> partitioning (p1 FAT32 boot @64M, p2 ext4 root)"
# p1: FAT32 boot (64 MiB @ 1 MiB); p2: ext4 root (rest of disk).
printf 'label: dos\nstart=2048,size=131072,type=1c\ntype=83\n' | sfdisk "$IMG" >/dev/null

# -P (--partscan) is required: without it the kernel never creates ${LOOP}pN.
LOOP=$(losetup -fP --show "$IMG")
for _ in $(seq 1 40); do [ -b "${LOOP}p1" ] && [ -b "${LOOP}p2" ] && break; sleep 0.5; done
if [ ! -b "${LOOP}p1" ]; then
    command -v partprobe >/dev/null && partprobe "$IMG" || true
    for _ in $(seq 1 40); do [ -b "${LOOP}p1" ] && [ -b "${LOOP}p2" ] && break; sleep 0.5; done
fi
[ -b "${LOOP}p1" ] && [ -b "${LOOP}p2" ] || { echo "partition devices never appeared"; exit 1; }

echo "==> formatting filesystems"
mkfs.vfat -F 32 -n BOOT "${LOOP}p1" >/dev/null
mke2fs -t ext4 -L rootfs -q "${LOOP}p2"

mkdir -p "$WORK/boot" "$WORK/root"
mount "${LOOP}p1" "$WORK/boot"
mount "${LOOP}p2" "$WORK/root"

echo "==> copying firmware to boot partition"
cp "$FW"/bootcode.bin "$FW"/start.elf "$FW"/kernel8.img "$WORK/boot/"

cat > "$WORK/boot/config.txt" <<'EOF'
arm_64bit=1
EOF

# Dual console: serial0 (aux UART) is the RPi3 default; ttyAMA0 covers the
# PL011 on real hardware. Both gettys are enabled in the image.
# quiet: hide kernel console text. No boot branding or splash on this build —
# startup stays plain; Plymouth is intentionally not used (it kernel-panicked
# earlier builds).
cat > "$WORK/boot/cmdline.txt" <<'EOF'
# net.ifnames=0 keeps legacy names (eth0) so the interfaces stanza and
# systemd-networking match regardless of USB NIC MAC.
console=serial0,115200 console=ttyAMA0,115200 quiet net.ifnames=0 rootwait root=/dev/mmcblk0p2 rw
EOF

echo "==> copying rootfs into image (chromium makes this take a moment)"
# The artifact on drvfs cannot hold device nodes, so recreate the standard set here.
rm -rf "$WORK/root/dev"
mkdir -p "$WORK/root/dev/pts" "$WORK/root/dev/shm"
chmod 755 "$WORK/root/dev/pts"
chmod 1777 "$WORK/root/dev/shm"
mknod -m 666 "$WORK/root/dev/null"    c 1 3
mknod -m 666 "$WORK/root/dev/zero"    c 1 5
mknod -m 666 "$WORK/root/dev/full"    c 1 7
mknod -m 666 "$WORK/root/dev/random"  c 1 8
mknod -m 666 "$WORK/root/dev/urandom" c 1 9
mknod -m 666 "$WORK/root/dev/tty"     c 5 0
mknod -m 600 "$WORK/root/dev/console" c 5 1
mknod -m 666 "$WORK/root/dev/ptmx"    c 5 2
rsync -a --delete "$ROOTFS"/ "$WORK/root/"
# The native rootfs may carry its own dev/* entries (device nodes or stale
# files) — wipe the whole directory and recreate a clean, correct set.
rm -rf "$WORK/root/dev"
mkdir -p "$WORK/root/dev/pts" "$WORK/root/dev/shm"
chmod 755 "$WORK/root/dev/pts"
chmod 1777 "$WORK/root/dev/shm"
mknod -m 666 "$WORK/root/dev/null"    c 1 3
mknod -m 666 "$WORK/root/dev/zero"    c 1 5
mknod -m 666 "$WORK/root/dev/full"    c 1 7
mknod -m 666 "$WORK/root/dev/random"  c 1 8
mknod -m 666 "$WORK/root/dev/urandom" c 1 9
mknod -m 666 "$WORK/root/dev/tty"     c 5 0
mknod -m 600 "$WORK/root/dev/console" c 5 1
mknod -m 666 "$WORK/root/dev/ptmx"    c 5 2

sync
umount "$WORK/boot"
umount "$WORK/root"
losetup -d "$LOOP"; LOOP=""

ls -lh "$IMG" | awk '{print "image size: " $5}'
echo "OK: image ready at $IMG"
