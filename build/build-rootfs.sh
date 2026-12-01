#!/bin/bash
# Build the arm64 kiosk rootfs (Debian bookworm) via debootstrap cross-build,
# using qemu-aarch64 user-mode emulation for guest binaries. Run as root in WSL.
set -euo pipefail
cd "$(dirname "$0")/.."

# Build on WSL-NATIVE ext4: drvfs (\mnt/e) breaks tar symlink extraction
# during debootstrap stage 1 (EEXIST on pam.7.gz). The finished tree is then
# synced to out/rootfs for make-image.sh.
ROOTFS=${1:-$HOME/kioskbuild/rootfs}
ARTIFACT=out/rootfs
SUITE=bookworm
MIRROR=http://deb.debian.org/debian
QEMU=/usr/bin/qemu-aarch64-static
# QEMU_LD_PREFIX is the key: it makes qemu resolve the guest rootfs's dynamic
# linker for EVERY binary in the qemu -> chroot -> bash chain. Without it, nested
# binaries (bash inside chroot) fail with "Invalid ELF image" / "loading ...".
export QEMU_LD_PREFIX="$ROOTFS"

# guest() runs a shell command inside the built rootfs under qemu user emulation.
# NOTE: must use the GUEST's own chroot binary ($ROOTFS/sbin/chroot) — the host
# x86-64 chroot cannot be exec'd by qemu-user ("Invalid ELF image").
guest() { "$QEMU" "$ROOTFS/sbin/chroot" "$ROOTFS" bash -c "$1"; }

# Ubuntu 24.04 dropped the raspberry-pi-firmware package, so fetch the boot
# files straight from the official Raspberry Pi firmware repository.
FWDIR=/usr/lib/raspberrypi/firmware
if [ ! -f "$FWDIR/bootcode.bin" ]; then
    echo "==> downloading Raspberry Pi firmware (bootcode.bin, start.elf, kernel8.img)"
    mkdir -p "$FWDIR"
    base=https://raw.githubusercontent.com/raspberrypi/firmware/master/boot
    for f in bootcode.bin start.elf kernel8.img; do
        curl -fsSL "$base/$f" -o "$FWDIR/$f"
    done
fi

mkdir -p "$ROOTFS"

if [ ! -f "$ROOTFS/etc/os-release" ]; then
    echo "==> debootstrap stage 1 (foreign, arm64)"
    # --include=wget: second-stage needs a downloader inside the foreign rootfs
    debootstrap --foreign --arch=arm64 --include=wget "$SUITE" "$ROOTFS" "$MIRROR"
    echo "==> ensuring wget downloader present (host-side, before stage 2)"
    # NOTE: foreign debootstrap's '--include=wget' does not reliably land wget in
    # the tree on this build, so stage 2 fails with 'You must install wget'. We add
    # it host-side (dpkg-deb extraction is just file copy — reliable) before stage 2.
    if [ ! -x "$ROOTFS/usr/bin/wget" ]; then
      mkdir -p "$ROOTFS/.tool"
      ( cd "$ROOTFS/.tool" && \
        curl -fsSL --max-time 120 http://ftp.de.debian.org/debian/dists/bookworm/main/binary-arm64/Packages.gz | gunzip > P64 && \
        FN=$(grep -E "^Filename:.*pool/main/w/wget/wget_[^ ]*_arm64.deb$" P64 | sort -V | tail -1 | cut -d' ' -f2) && \
        curl -fsSL --max-time 180 "http://ftp.de.debian.org/debian/$FN" -o wget.deb && \
        dpkg-deb -x wget.deb "$ROOTFS" ) && echo "wget added host-side" || echo "WARN: wget add failed"
      rm -rf "$ROOTFS/.tool"
    fi
    echo "==> debootstrap stage 2 (via qemu-aarch64)"
    guest "/debootstrap/debootstrap --second-stage"
fi

# ---------------------------------------------------------------------------
# ANOMALY GUARD: guest-side writes via qemu-aarch64-static have been observed to
# silently vanish during some invocations (RC=0, no VFS write events — see
# HANDOVER.md). Host-side writes are reliable. So every critical mutation is done
# or verified from the host side, with retries.
# ---------------------------------------------------------------------------
# dpkg status DB is the source of truth (written by apt itself); file visibility in
# this tree can lag behind or be invisible to sibling processes during an invocation
# (observed anomaly — writes land late). Poll for files, then fall back to the DB.
dpkg_installed() { grep -A2 "^Package: $1$" "$ROOTFS/var/lib/dpkg/status" 2>/dev/null | grep -q "install ok installed"; }
verify_pkgs() {
    local i
    for i in 1 2 3 4 5; do
        if [ -e "$ROOTFS/usr/bin/chromium" ] && [ -e "$ROOTFS/usr/sbin/cupsd" ] \
           && [ -e "$ROOTFS/usr/sbin/lightdm" ] && [ -e "$ROOTFS/usr/sbin/sshd" ]; then
            return 0
        fi
        sleep 3
    done
    local ok=1 p
    for p in chromium cups-daemon lightdm openssh-server; do
        if ! dpkg_installed "$p"; then echo "  NOT INSTALLED (dpkg): $p"; ok=0; fi
    done
    return $ok
}

echo "==> installing packages (chromium is large; this takes a few minutes)"
export DEBIAN_FRONTEND=noninteractive
# WSL + qemu-user quirk (verified 2026-11-24): guest processes get EACCES when opening
# the rootfs's /dev/null for writing, even as root with full capabilities — CAP_DAC_OVERRIDE
# is not honored on this path. apt-key/gpgv redirect to /dev/null, so make it world-writable
# before any apt invocation. The shipped image is unaffected: a real kernel provides the
# genuine device node at boot.
chmod 666 "$ROOTFS/dev/null" 2>/dev/null || true
SL="$ROOTFS/etc/apt/sources.list"
sed -i 's/\r$//' "$SL" 2>/dev/null || true
if ! grep -q '^deb http://deb.debian.org/debian bookworm main$' "$SL"; then
    printf 'deb http://deb.debian.org/debian bookworm main\n' > "$SL"
fi
echo "sources.list now: $(cat "$SL")"

APT_PKGS='openssh-server lightdm xorg xserver-xorg-core xserver-xorg-input-libinput \
    xinit x11-utils x11-xserver-utils dbus-x11 scrot \
    chromium openbox unclutter cups cups-client cups-ipp-utils \
    novnc x11vnc websockify \
    network-manager wpasupplicant iw \
    python3 curl ca-certificates fonts-liberation iproute2'
attempt=1
while :; do
    if guest "apt-get update -qq && apt-get install -y --no-install-recommends $APT_PKGS"; then break; fi
    echo "apt-get attempt $attempt failed (rc=$?)"
    attempt=$((attempt+1))
    [ "$attempt" -gt 4 ] && { echo "FATAL: apt-get keeps failing"; exit 1; }
    sleep 5
done
# Verify from the host that the packages actually landed (silent-write guard).
if ! verify_pkgs; then
    echo "WARNING: package state unclear — re-running apt-get install"
    guest "apt-get install -y --no-install-recommends $APT_PKGS" || true
    verify_pkgs || { echo "FATAL: packages not installed per dpkg status DB"; exit 1; }
fi
# lightdm's runtime dir is created by its postinst on a normal install; make
# sure it survived the qemu-user build — without it lightdm exits 1 at boot.
mkdir -p "$ROOTFS/var/lib/lightdm/data"
chmod 700 "$ROOTFS/var/lib/lightdm/data"
echo "package verification OK (chromium, cups-daemon, lightdm, openssh-server installed)"
# Restore the standard sources.list so the shipped image is a normal Debian config.
sed -i "s/^deb \[trusted=yes\] /deb /" "$SL"
echo "sources.list restored: $(cat "$SL")"

# Dedicated autologin account (kiosk-auto) — never reuses an existing login
# user, so locking its password cannot break anyone's real access.
KIOSK_USER=kiosk-auto
echo "==> creating $KIOSK_USER user (no password login; autologin only)"
guest "useradd -m -s /bin/bash $KIOSK_USER && usermod -p '*' $KIOSK_USER \
       && usermod -aG video,render,input,plugdev $KIOSK_USER" || true
if ! grep -q "^$KIOSK_USER:" "$ROOTFS/etc/passwd"; then
    echo "WARNING: guest useradd lost — creating $KIOSK_USER user host-side"
    mkdir -p "$ROOTFS/home/$KIOSK_USER" && chmod 700 "$ROOTFS/home/$KIOSK_USER"
    printf '%s:x:1000:1000::/home/%s:/bin/bash\n' "$KIOSK_USER" "$KIOSK_USER" >> "$ROOTFS/etc/passwd"
    for g in video render input plugdev; do
        if grep -q "^$g:" "$ROOTFS/etc/group"; then
            awk -F: -v g="$g" -v u="$KIOSK_USER" '$1==g {print $0 ","u} !($1==g)' "$ROOTFS/etc/group" > /tmp/grp.new && mv /tmp/grp.new "$ROOTFS/etc/group"
        fi
    done
fi
grep -q "^$KIOSK_USER:" "$ROOTFS/etc/passwd" || { echo "FATAL: $KIOSK_USER user missing"; exit 1; }
echo "$KIOSK_USER user verified in etc/passwd"

echo "==> copying kiosk overlay files"
rsync -a rootfs/ "$ROOTFS/"
chmod 755 "$ROOTFS/usr/local/bin/kiosk-admin.py" \
         "$ROOTFS/usr/local/bin/kiosk-session.sh" \
         "$ROOTFS/usr/local/bin/kiosk-launch.sh"
chmod 644 "$ROOTFS/etc/systemd/system/kiosk-admin.service" \
          "$ROOTFS/etc/lightdm/lightdm.conf.d/10-kiosk.conf" \
          "$ROOTFS/etc/kiosk/config.json"

# Networking: bring up eth0 with DHCP (QEMU user-mode net gives 10.0.2.x;
# real hardware gets a normal lease). bookworm ships dhcpcd5 instead of
# ISC dhclient, so point ifupdown at it.
mkdir -p "$ROOTFS/etc/network"
cat > "$ROOTFS/etc/network/interfaces" <<'EOF'
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
    hostname kiosk
EOF
chmod 644 "$ROOTFS/etc/network/interfaces"
mkdir -p "$ROOTFS/etc/default"
printf 'IFUPDOWN_DHCLIENT="/usr/sbin/dhcpcd"\n' > "$ROOTFS/etc/default/ifupdown"
chmod 644 "$ROOTFS/etc/default/ifupdown"

# NetworkManager is the networking stack (Wi-Fi + wired, managed from the
# admin panel). Make sure the legacy DHCP client cannot fight over eth0.
rm -f "$ROOTFS/etc/systemd/system/multi-user.target.wants/dhcpcd5.service" \
      "$ROOTFS/etc/systemd/system/multi-user.target.wants/ifupdown.service"
ln -sf /dev/null "$ROOTFS/etc/systemd/system/dhcpcd5.service" 2>/dev/null || true
ln -sf /dev/null "$ROOTFS/etc/systemd/system/ifupdown.service" 2>/dev/null || true

echo "==> enabling services + hostname"
guest 'systemctl enable ssh cups lightdm NetworkManager kiosk-admin kiosk-provision \
       kiosk-scheduler kiosk-vnc serial-getty@ttyAMA0 serial-getty@ttyAMA1 \
       && hostname kiosk' || true
# Verify the wanted-symlinks from the host; create any that were lost (they are plain files).
WANTS="$ROOTFS/etc/systemd/system"
declare -A SYMS=(
    ["multi-user.target.wants/ssh.service"]="/lib/systemd/system/ssh.service"
    ["multi-user.target.wants/cups.service"]="/lib/systemd/system/cups.service"
    ["graphical.target.wants/lightdm.service"]="/lib/systemd/system/lightdm.service"
    ["multi-user.target.wants/kiosk-admin.service"]="/etc/systemd/system/kiosk-admin.service"
    ["multi-user.target.wants/kiosk-scheduler.service"]="/etc/systemd/system/kiosk-scheduler.service"
    ["multi-user.target.wants/kiosk-vnc.service"]="/etc/systemd/system/kiosk-vnc.service"
    # Debian's unit file is capital-N: NetworkManager.service
    ["multi-user.target.wants/NetworkManager.service"]="/lib/systemd/system/NetworkManager.service"
    ["multi-user.target.wants/kiosk-provision.service"]="/etc/systemd/system/kiosk-provision.service"
    ["getty.target.wants/serial-getty@ttyAMA0.service"]="/lib/systemd/system/serial-getty@.service"
    # QEMU's raspi3b machine registers the PL011 as ttyAMA1 (aux UART probe
    # fails there); on real hardware it is ttyAMA0. Enable both — whichever
    # device exists gets a login prompt, the other times out harmlessly.
    ["getty.target.wants/serial-getty@ttyAMA1.service"]="/lib/systemd/system/serial-getty@.service"
)
for rel in "${!SYMS[@]}"; do
    if [ ! -L "$WANTS/$rel" ]; then
        mkdir -p "$WANTS/$(dirname "$rel")"
        ln -sf "${SYMS[$rel]}" "$WANTS/$rel"
        echo "  recreated symlink: $rel"
    fi
done
[ -f "$ROOTFS/etc/hostname" ] && grep -q '^kiosk$' "$ROOTFS/etc/hostname" || printf 'kiosk\n' > "$ROOTFS/etc/hostname"
echo "service enablement verified"

echo "==> cleaning apt cache"
guest 'apt-get clean && rm -rf /var/lib/apt/lists/*'

echo "==> syncing finished tree to $ARTIFACT"
# Drop debug artifacts left at the build-tree top level by GPG diagnostics.
rm -f "$ROOTFS/msg.txt" "$ROOTFS/msgdata" "$ROOTFS/msgdata.sig" \
      "$ROOTFS/tmp-test.asc" "$ROOTFS/inrelease-test" \
      "$ROOTFS/stable-bin.gpg" "$ROOTFS/official-stable.asc"
rm -rf "$ROOTFS/debootstrap"   # drop the stage-2 bootstrap dir from the artifact
# dev/* are device nodes — they cannot exist on the Windows (drvfs) artifact
# location; make-image.sh recreates them inside the ext4 partition.
mkdir -p "$ARTIFACT"
rsync -a --delete --exclude='dev/*' "$ROOTFS/" "$ARTIFACT/"
du -sh "$ARTIFACT" | awk '{print "rootfs size: " $1}'
echo "OK: rootfs ready at $ARTIFACT (build tree kept at $ROOTFS)"
