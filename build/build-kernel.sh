#!/bin/bash
# Build a generic ARM64 kernel for QEMU `-M virt` testing.
# The RPi firmware kernel (kernel8.img) only boots on the raspi3b machine,
# whose memory map conflicts with our DTB — so for emulator tests we use a
# standard arm64 kernel with virtio + PL011 built in (no module tree needed).
# Run as root in WSL:  bash build/build-kernel.sh
set -euo pipefail
cd "$(dirname "$0")/.."

WORK=$HOME/kioskbuild
mkdir -p "$WORK/virt-kernel"
LOG="$WORK/kernel-build.log"

VER=$(curl -s https://www.kernel.org/releases.json | python3 -c '
import json, sys
d = json.load(sys.stdin)
rel = [r for r in d["releases"] if r.get("moniker") == "stable"]
# Prefer the 6.12.y LTS line (proven on QEMU virt); fall back to newest stable.
cand = [r for r in rel if r["version"].startswith("6.12.")]
print((cand or rel)[0]["version"])
')
echo "==> building kernel $VER" | tee "$LOG"

cd "$WORK"
MAJOR=${VER%%.*}
[ -f "linux-$VER.tar.xz" ] || wget -q "https://cdn.kernel.org/pub/linux/kernel/v${MAJOR}.x/linux-$VER.tar.xz" >>"$LOG" 2>&1
tar xf "linux-$VER.tar.xz" >>"$LOG" 2>&1
cd "linux-$VER"

make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- defconfig >>"$LOG" 2>&1
# Our rootfs has no module tree — force the drivers QEMU virt needs to be built-in.
sed -i \
    -e 's/^CONFIG_VIRTIO_BLK=.*/CONFIG_VIRTIO_BLK=y/' \
    -e 's/^CONFIG_VIRTIO_NET=.*/CONFIG_VIRTIO_NET=y/' \
    -e 's/^CONFIG_VIRTIO_MMIO=.*/CONFIG_VIRTIO_MMIO=y/' \
    -e 's/^CONFIG_SERIAL_AMBA_PL011=.*/CONFIG_SERIAL_AMBA_PL011=y/' \
    .config
yes "" | make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig >>"$LOG" 2>&1
grep -E "^(CONFIG_VIRTIO_BLK|CONFIG_VIRTIO_NET|CONFIG_VIRTIO_MMIO|CONFIG_SERIAL_AMBA_PL011)=" .config | tee -a "$LOG"

make -j"$(nproc)" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- Image >"$WORK/kernel-make.log" 2>&1
cp arch/arm64/boot/Image "$WORK/virt-kernel/Image-$VER"
echo "KERNEL BUILD OK: $VER -> $WORK/virt-kernel/Image-$VER" | tee -a "$LOG"
