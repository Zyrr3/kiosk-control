<p align="center">
  <img src="rootfs/usr/local/share/kiosk/logo.svg" alt="Kiosk Control logo" width="104">
</p>

# Kiosk Control
### Turn any Debian machine into a dedicated fullscreen-browser kiosk

Kiosk Control installs a self-booting kiosk stack onto an **existing Debian**
system — a Raspberry Pi 3/4 (arm64) or an x86-64 PC / VM — and boots it straight
into a fullscreen browser tab pointing at one website, with no desktop or shell
to escape to. This repo ships the installer and admin panel; **it is not its own
operating system.**

> 💚 **Quick start — run it in a virtual machine (no hardware needed).**
> The fastest way to try Kiosk Control is the prebuilt QEMU image. It boots into
> the kiosk browser and exposes the admin panel on your **host** at
> `http://localhost:8080` (login `kiosk`). See **[Run in a VM](#run-in-a-vm)**.

Works on any recent Debian — the installer auto-detects the release from
`/etc/os-release`, so it runs on **Debian 12 (bookworm)**, **Debian 13 (trixie)**
and newer, on **arm64** (Raspberry Pi) or **amd64** (x86-64 PC / VM). The QEMU
test image is built from a fixed bookworm base purely for reproducibility; the
installer itself has no hardcoded codename.

A password-protected web admin panel on port **8080** configures everything:
kiosk URL, multi-monitor display settings (per-output resolution / rotation /
refresh / position), network printers (CUPS/IPP), an in-browser **web terminal**,
reboot/shutdown controls, **live remote screen view (noVNC) + screenshots**,
one-click **system updates** with live log, time/date & NTP management, SSH
toggle, a Services tab with live CPU/MEM graphs, service log viewer, config
backup/restore, device rename (set the host name so the Pi is findable on the
network via SMB/mDNS) — and live system status showing the real OS version.

The panel uses a **left-sidebar** navigation: a Dashboard plus settings panels
(Kiosk, Display, Power, Time, Security, Network, Printers, Services, Remote,
Terminal, Updates, Backup, Logs). Built for testing in **QEMU** (`raspi3b`
machine type) — no physical Pi needed.

## ✨ Features

- **Autologin browser session** — LightDM autologins user `kiosk` into a
  session script that launches the browser (Thorium by default, Chromium
  optional) in `--kiosk` mode. If the browser crashes it is relaunched
  automatically (with a crash-loop guard: 5 restarts / 300 s → 30 s cooldown).
  Screen blanking and DPMS are disabled.
- **Web admin panel** (`http://<host>:8080`) — vanilla-JS UI split across three
  files in `rootfs/usr/local/share/kiosk/`: `admin.html` (markup), `admin.css`
  (styles) and `admin-ui.js` (logic), served as external assets that **always
  load fresh** so self-updates take effect without a hard reload. Password login
  uses a PBKDF2-SHA256 hash stored in config, with token-cookie sessions:
  - *Kiosk* tab: target URL (home page) + extra browser flags, one-click
    restart, and an **idle timeout** — after N seconds of no touch/mouse/keyboard
    activity the browser returns to the home page (a stdlib input-idle detector
    owns the lifecycle and self-heals on crash). Set 0 to disable.
  - *Display* tab: **multi-monitor** — one card per connected output (enable,
    resolution, refresh rate, rotation, auto or explicit position) plus global
    scale; applied live via `xrandr` and persisted to `/etc/kiosk/config.json`
    (re-applied at every boot).
  - *Printers* tab: add/remove network printers (IPP, socket, SMB URIs) through
    CUPS `lpadmin`, per-printer test-page button.
  - *Network & Wi-Fi* panel: a **device-rename** field to set the host name so
    the Pi resolves on the network (SMB/mDNS), live connection overview
    (interfaces, IPs, gateway, DNS), **Wi-Fi scan** with one-click connect
    (password box), saved-network list with disconnect/remove, and wired
    Ethernet settings (DHCP or static IP/netmask/gateway/DNS) — all applied
    immediately via NetworkManager.
  - *Services* tab: every systemd unit as a row with live **CPU % / memory
    sparkline graphs**, uptime, PID and colour status dot (green = up, orange =
    starting, red = down/failed), including the browser pseudo-row.
  - *System* tab: uptime / memory / IP / browser state / `lpstat` output,
    **Reboot** and **Shutdown** buttons, admin password change, plus time & date
    (timezone + NTP sync), SSH enable/disable toggle, a service log viewer
    (`journalctl` per unit) and config backup/restore (download/upload the full
    `config.json`).
  - *Updates* tab: two update paths — (1) **Kiosk software self-update** from
    the GitHub repo (one command pulls every commit ahead of the installed
    build, applies it, and restarts services), with a live per-commit progress
    view; (2) **System updates** — check/install APT packages with a live
    streamed apt log, upgradable-package list, and reboot-required indicator.
    A built-in *GitHub connection* control lets you save a token so the
    self-update checker never silently reports "up to date" after hitting
    GitHub's anonymous 60/hour rate limit. Choose between the **stable**
    (version-gated) or **beta** (every commit) update channel, and optionally
    let it check and install automatically on a set interval.
  - *Screen* tab: **live remote view of the kiosk display** via noVNC
    (x11vnc + websockify on port 6080) plus an on-demand screenshot button.
  - *Terminal* tab: interactive root shell over a WebSocket (`/ws/terminal`,
    RFC6455 implemented in pure Python stdlib) — full bash with proper job
    control (controlling tty via `setsid` + `TIOCSCTTY`) and resize support.
- **Browser tuned for Pi** — kiosk mode plus a researched low-end-device flag
  set (`--enable-low-end-device-mode --disable-dev-shm-usage
  --disable-background-networking --disable-component-update --hide-scrollbars
  --disable-renderer-backgrounding` and more) to keep memory/CPU usage down on
  the Pi. Thorium is the default engine (a faster Chromium fork); it falls back
  to Chromium so a device that hasn't installed Thorium yet still launches.
- **Single source of truth** — all settings live in `/etc/kiosk/config.json`;
  the API validates every write and saves atomically (tmp file + rename).
- **Self-healing guards** — three systemd timers keep a stuck box alive:
  `kiosk-watchdog.timer` restarts dead/hung services and reboots after repeated
  failures; `kiosk-netguard.timer` detects a dead default route/DNS, restarts
  NetworkManager (3 fails) or reboots (~10 min down); `kiosk-pagehealth.timer`
  probes Chromium's CDP endpoint and relaunches the browser if it stops
  responding for ~6 minutes.
- **Recovery paths kept open** — SSH server enabled (`root`/`kiosk` accounts),
  tty2–tty6 consoles untouched, serial console on UART.

## 🖥️ Supported systems

| Target | Arch | Where |
|---|---|---|
| Raspberry Pi 3/4/5 | arm64 | RPi OS or any Debian 12/13 image |
| x86-64 PC | amd64 | any Debian 12/13 install |
| Virtual machine | arm64 / amd64 | QEMU (TCG or KVM) — see **[Run in a VM](#run-in-a-vm)** |
| QEMU test image | arm64 | `make run` — raspi3b TCG emulation, no hardware |

The installer reads `/etc/os-release` and adapts automatically. The only
codename hard-coded anywhere is the **QEMU build base** (`build-rootfs.sh`,
`bookworm`) — that keeps test images reproducible; it does **not** limit what
the installer will run on.

## 🚀 Run in a VM

You don't need hardware to develop or demo Kiosk Control — boot it in a virtual
machine and reach the admin panel from your host. Three options, slowest →
fastest to set up:

### Option A — boot the prebuilt QEMU image (`make run`)

The quickest path. This uses TCG emulation (software CPU translation), so it
works **anywhere**, including inside WSL on Windows. Boot is slow (~1–3 min) and
Chromium is sluggish — normal for emulation.

```bash
make build     # debootstrap arm64 rootfs, install chromium/lightdm/cups/ssh  (~5-10 min)
make image     # assemble out/kiosk.img (4 GB raw SD image)
make run       # boot it — a GTK window shows the kiosk display
```

On boot, Chromium shows the **about page** (`/about`) — a first-boot screen that
shows this kiosk's IP and a link to the admin panel. The admin panel is forwarded
to your host:

- Admin panel → **`http://localhost:8080`** on the host (login `kiosk`)
- Serial console → `telnet localhost 4555` (login `kiosk`, no password)
- QEMU monitor → `telnet localhost 4557`

> On a plain Linux host you can add `-enable-kvm` to `qemu-run.sh` for a much
> faster boot; KVM is not available inside WSL, so TCG is the default there.

### Option B — a KVM-accelerated QEMU VM (faster)

For real speed on a Linux host, run the same image with hardware acceleration.
With KVM enabled the boot takes seconds and Chromium is responsive:

```bash
# from the repo root, after `make image`
qemu-system-aarch64 -M raspi3b -m 1024 -smp 4 -enable-kvm \
    -kernel /usr/lib/raspberrypi/firmware/kernel8.img \
    -dtb out/dtb/bcm2710-rpi-3-b.dtb \
    -append "console=ttyAMA0,115200 root=/dev/mmcblk0p2 rootwait rw" \
    -sd out/kiosk.img \
    -device usb-kbd -device usb-tablet \
    -netdev user,id=net0,hostfwd=tcp::8080-:8080 \
    -device usb-net,netdev=net0
```

Same host-side result: open **`http://localhost:8080`**.

### Option C — install into any x86-64 VM (VirtualBox / VMware / KVM)

Prefer a normal desktop VM? Create a Debian 12 or 13 VM with at least **2 vCPU**,
**2 GB RAM** and **20 GB** disk, then run the installer inside it.

```bash
# inside the fresh Debian VM (as root)
git clone <this repo> && cd Kiosk
sudo ./install-kiosk.sh            # autologin user: kiosk
sudo reboot
```

After reboot the VM goes straight into the fullscreen browser. Reach the admin
panel from your host by mapping port 8080:

- **VirtualBox** → VM settings → Network (NAT) → Port Forwarding → add
  `Host IP 8080` → `Guest IP 127.0.0.1`, port `8080`. Then open
  `http://localhost:8080`.
- **VMware** → VM settings → Network Adapter (NAT) → Port Forwarding → add a TCP
  entry `8080 → 8080`. Then open `http://localhost:8080`.
- **KVM / virt-manager** → give the VM a static IP on your LAN, or use
  `virt-copy-in`/`ssh` to run the installer and reach it by that IP.

> The browser fills the *VM's* screen, not your host desktop — open the admin
> panel in a separate browser window on your host to configure it. For a
> headless VM (no on-screen display), use the **Screen** tab's noVNC view.

## 🏗️ Build & run

```bash
make build     # debootstrap arm64 rootfs, install chromium/lightdm/cups/ssh  (~5-10 min)
make image     # assemble out/kiosk.img (4 GB raw SD image)
make run       # boot in QEMU (TCG emulation, ~2 min) — GTK window appears on Windows; serial: telnet localhost 4555
```

## 🚀 Install onto an existing Debian system (RPi OS or x86-64)

Prefer a plain Debian install over our QEMU test image? `install-kiosk.sh` applies
the exact same kiosk stack to any **Debian** installation — Raspberry Pi OS
arm64 or a regular x86-64 machine. Verified end-to-end on fresh **bookworm** and
**trixie** (Debian 12 & 13) systems.

```bash
# copy this repo (or just install-kiosk.sh + the rootfs/ folder) to the target,
sudo ./install-kiosk.sh                  # autologin user: kiosk
KIOSK_USER=pi sudo ./install-kiosk.sh    # ...or reuse an existing account
KIOSK_HOSTNAME=kiosk1 sudo ./install-kiosk.sh   # optional hostname
```

It installs the full package set (chromium, lightdm, xorg, cups + printer
tools, noVNC/x11vnc, ssh), copies the admin panel / scheduler / VNC units and
configs from `rootfs/`, creates or reuses the autologin user (password locked —
autologin only), and enables all services. Re-running is safe: an existing
`/etc/kiosk/config.json` and boot image are kept (backed up as `.bak.*`).

```bash
sudo ./uninstall-kiosk.sh                       # remove services + kiosk files
sudo ./uninstall-kiosk.sh --remove-packages     # also purge the apt packages
sudo ./uninstall-kiosk.sh --delete-user         # also delete the kiosk account
```

After reboot (or `systemctl restart lightdm`) the machine goes straight into the
fullscreen browser; admin panel at `http://<host>:8080`, password `kiosk`.

## 🌱 First-boot provisioning (`/boot/kiosk.conf`)

Before the first boot you can't reach the web UI (no network yet). Put a plain INI
file named **`kiosk.conf`** on the FAT32 `/boot` partition — it is picked up
automatically at every boot until it has been applied successfully, then archived
to `/var/lib/kiosk/provisioned/`. Any failed section leaves the file in place so
it retries on the next boot.

```ini
# /boot/kiosk.conf  (all sections optional)
[wifi]
ssid = MyCoffeeShopWiFi
password = hunter2

[ethernet]            # mode = dhcp | static
mode = static
address = 192.168.1.50
netmask = 255.255.255.0
gateway = 192.168.1.1
dns = 1.1.1.1, 8.8.8.8

[admin]
password = kiosk      # change the admin-panel password before anyone else can see it

[kiosk]
url = https://example.com/portal   # website to show
```

On a real SD card: `sudo mount /dev/sdX1 /mnt && sudo cp kiosk.conf /mnt/ &&
sudo umount /mnt`. On the QEMU image it lives at `/boot/kiosk.conf` inside the
raw disk (the smoke test exercises exactly this path).

## 🧪 Test

With QEMU running:

```bash
make test      # python tools/smoke_test.py — 37 checks: auth, config persistence,
               # status, printer pipeline, WS terminal (incl. job-control check),
               # updates run, logs, time/SSH round-trips, noVNC serving, screenshot
```

The smoke test adds a fake IPP printer (`192.0.2.1`), sends a CUPS test page
(CUPS accepts the job into the queue; delivery to the nonexistent host fails —
expected for a prototype), then removes it again. It also runs a real
background `apt-get update` and polls it to completion, so expect ~3–5 min.

## 🔐 Default credentials & recovery

| What | Value / command |
|---|---|
| Admin panel password | `kiosk` (change it in the System tab) |
| SSH user | `root` (password login enabled; set your own) or `kiosk` (no password — autologin only) |
| Serial console | UART 115200 → QEMU: `telnet localhost 4555` |
| Re-enter kiosk after tinkering | reboot, or restart the lightdm session |

## 📁 Layout

```
Kiosk/
├── install-kiosk.sh             # universal installer for existing Debian systems (arm64 + amd64)
├── uninstall-kiosk.sh           # clean removal (--remove-packages / --delete-user)
├── Makefile                     # build / image / run / test targets (WSL)
├── build/
│   ├── build-rootfs.sh          # debootstrap arm64 + packages + kiosk setup (bookworm base)
│   ├── make-image.sh            # raw SD image: FAT32 boot part + ext4 rootfs
│   └── qemu-run.sh              # QEMU raspi3b (TCG), serial console, port fwd
├── rootfs/                      # overlay copied into the guest at build time
│   ├── etc/kiosk/config.json    # default config (default password: kiosk)
│   ├── etc/systemd/system/{kiosk-admin,kiosk-provision,kiosk-scheduler,kiosk-vnc,kiosk-watchdog,kiosk-netguard,kiosk-pagehealth}.{service,timer}
│   ├── etc/lightdm/lightdm.conf.d/10-kiosk.conf
│   ├── usr/share/xsessions/kiosk.desktop
│   └── usr/local/bin/{kiosk-admin.py,kiosk-session.sh,kiosk-launch.sh,kiosk-idle.py,kiosk-vnc.sh}
├── rootfs/usr/local/share/kiosk/{admin.html,admin.css,admin-ui.js,about.html,demo.html}
├── tools/smoke_test.py          # 37-check E2E test (auth/config/outputs/WS terminal/printers/updates/noVNC/screenshot)
└── tools/guest_probe.py         # run shell commands inside the live guest via the admin WS terminal
```

## 📚 Design notes & references

- Chromium `--kiosk` + process watchdog — pattern from **minimalKioskOS** and
  **pikiosk** (crash-recovery loop).
- Debian-based reliability focus, forced display resolution — **AnotterKiosk**.
- Admin UI on port 8080 — **pikiosk**; ours is dependency-free Python stdlib.
- Crash-loop guard bounds (5 restarts / 300 s → cooldown), no-blank display,
  and preserved recovery consoles follow the `linux-kiosk-setup` skill guidance.
