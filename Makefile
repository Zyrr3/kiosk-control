# Raspberry Pi kiosk distro — build & run via WSL3 (Debian).
WSL := wsl -d Debian -u root -- bash -c

.PHONY: all build image run test clean

all: image

build: ## debootstrap arm64 rootfs + install chromium/lightdm/cups/ssh
	$(WSL) "cd /mnt/c/Projects/Kiosk && bash build/build-rootfs.sh"

image: ## assemble out/kiosk.img (FAT32 boot + ext4 root)
	$(WSL) "cd /mnt/c/Projects/Kiosk && bash build/make-image.sh"

run: ## boot in QEMU (GTK window on Windows, serial :4555, admin :8080)
	$(WSL) "cd /mnt/c/Projects/Kiosk && bash build/qemu-run.sh"

test: ## API smoke test against a running instance
	python tools/smoke_test.py

clean:
	$(WSL) "rm -rf out/rootfs out/kiosk.img out/mnt"
