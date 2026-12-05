# Kiosk Control
### Turn any Debian machine into a dedicated fullscreen-browser kiosk

Kiosk Control installs a self-booting kiosk stack onto an **existing Debian**
system — a Raspberry Pi 3/4 (arm64) or an x86-64 PC — and boots it straight into
a fullscreen Chromium tab pointing at one website, with no desktop or shell to
escape to. This repo ships the installer and admin panel; **it is not its own
operating system.**

> **Works on any recent Debian.** The installer auto-detects the release from
> `/etc/os-release`, so it runs on **Debian 12 (bookworm)**, **Debian 13
> (trixie)**, and newer — on **arm64** (Raspberry Pi) or **amd64** (x86-64 PC).
> The QEMU test image is built from a fixed bookworm base purely for
> reproducibility; the installer itself has no hardcoded codename.

A password-protected web admin panel on port **8080** configures everything:
kiosk URL, multi-monitor display settings (per-output resolution / rotation /
refresh / position), network printers (CUPS/IPP), an in-browser **web terminal**,
reboot/shutdown controls, **live remote screen view (noVNC) + screenshots**,
one-click **system updates** with live log, time/date & NTP management, SSH
toggle, service log viewer, config backup/restore, device rename (set the host
name so the Pi is findable on the network via SMB/mDNS) — and live system status
showing the real OS version.

The panel uses a **left-sidebar** navigation: a Dashboard plus settings panels
(Kiosk, Display, Power, Time, Security, Network, Printers, Remote, Terminal,
Updates, Backup, Logs).

Built for testing in **QEMU** (`raspi3b` machine type) — no physical Pi needed.

## ✨ Features

- **Autologin browser session** — LightDM autologins user `kiosk` into a
  session script that launches Chromium `--kiosk`. If the browser crashes it is
  relaunched automatically (with a crash-loop guard: 5 restarts / 300 s → 30 s
  cooldown). Screen blanking and DPMS are disabled.
- **Web admin panel** (`http://<host>:8080`) — vanilla-JS UI split across three files in `rootfs/usr/local/share/kiosk/`: `admin.html` (markup), `admin.css` (styles), and `admin-ui.js` (logic), served as external assets with long-lived caching.
  password login (PBKDF2-SHA256 hash stored in config), token-cookie sessions:
  - *Kiosk* tab: target URL (home page) + extra Chromium flags, one-click
    restart, and an **idle timeout** — after N seconds of no touch/mouse/
    keyboard activity the browser returns to the home page (a stdlib input-idle
    detector owns the lifecycle and self-heals on crash). Set 0 to disable.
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
  - *System* tab: uptime / memory / IP / browser state / `lpstat` output,
    **Reboot** and **Shutdown** buttons, admin password change, plus
    time & date (timezone + NTP sync), SSH enable/disable toggle, a service
    log viewer (`journalctl` per unit), and config backup/restore
    (download/upload the full `config.json`).
  - *Updates* tab: two update paths — (1) **Kiosk software self-update** from
    the GitHub repo (one command pulls every commit ahead of the installed
    build, applies it, and restarts services), with a live per-commit progress
    view; (2) **System updates** — check/install APT packages with a live
    streamed apt log, upgradable-package list, and reboot-required indicator.
    A built-in *GitHub connection* control lets you save a free token so the
    self-update checker never silently reports "up to date" after hitting
    GitHub's anonymous 60/hour rate limit.
  - *Screen* tab: **live remote view of the kiosk display** via noVNC
    (x11vnc + websockify on port 6080) plus an on-demand screenshot button.
  - *Terminal* tab: interactive root shell over a WebSocket (`/ws/terminal`,
    RFC6455 implemented in pure Python stdlib) — full bash with proper job
    control (controlling tty via `setsid` + `TIOCSCTTY`) and resize support.
- **Chromium tuned for Pi** — kiosk mode plus a researched low-end-device flag
  set (`--enable-low-end-device-mode --disable-dev-shm-usage
  --disable-background-networking --disable-component-update --hide-scrollbars
  --disable-extensions` and more) to keep memory/CPU usage down on the Pi.
- **Single source of truth** — all settings live in `/etc/kiosk/config.json`;
  the API validates every write and saves atomically (tmp file + rename).
- **Recovery paths kept open** — SSH server enabled (`root`/`kiosk` accounts),
  tty2–tty6 consoles untouched, serial console on UART.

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
│   ├── etc/systemd/system/{kiosk-admin.service,kiosk-usbnet.service,kiosk-vnc.service}
│   ├── etc/lightdm/lightdm.conf.d/10-kiosk.conf
│   ├── usr/share/xsessions/kiosk.desktop
│   └── usr/local/bin/{kiosk-admin.py,kiosk-session.sh,kiosk-launch.sh,kiosk-vnc.sh}
├── rootfs/usr/local/share/kiosk/{admin.html,admin.css,admin-ui.js,about.html,demo.html}
├── tools/smoke_test.py          # 37-check E2E test (auth/config/outputs/WS terminal/printers/updates/noVNC/screenshot)
├── tools/guest_probe.py         # run shell commands inside the live guest via the admin WS terminal
└── out/                         # build artifacts: rootfs/, kiosk.img, logs
```

## 🖥️ Supported systems

| Target | Arch | Where |
|---|---|---|
| Raspberry Pi 3/4 | arm64 | RPi OS or any Debian 12/13 image |
| x86-64 PC | amd64 | any Debian 12/13 install |
| QEMU test image | arm64 | `make run` — raspi3b TCG emulation, no hardware |

The installer reads `/etc/os-release` and adapts automatically. The only
codename hard-coded anywhere is the **QEMU build base** (`build-rootfs.sh`,
`bookworm`) — that keeps test images reproducible; it does **not** limit what
the installer will run on.

## 🏗️ Build & run

```bash
make build     # debootstrap arm64 rootfs, install chromium/lightdm/cups/ssh  (~5-10 min)
make image     # assemble out/kiosk.img (4 GB raw SD image)
make run       # boot in QEMU (TCG emulation, ~2 min) — GTK window appears on Windows; serial: telnet localhost 4555
```

On boot, Chromium shows the **about page** (`/about`) — a first-boot screen that
shows this kiosk's IP address and a link to the admin panel, so you can connect
and configure it. Open **http://<ip>:8080** (or `http://localhost:8080` in QEMU)
and log in with the default password `kiosk`, then set your kiosk's page; the
next boot launches that page instead. The demo page (`/demo`) is still available
for testing.

## 🚀 Install onto an existing Debian system (RPi OS or x86-64)

Prefer a plain Debian install over our QEMU test image? `install-kiosk.sh` applies the
exact same kiosk stack to any **Debian** installation — Raspberry Pi OS (arm64)
or a regular x86-64 machine. Verified end-to-end on fresh **bookworm** and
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

After reboot (or `systemctl restart lightdm`) the machine goes straight into
the fullscreen browser; admin panel at `http://<host>:8080`, password `kiosk`.

## 🌱 First-boot provisioning (`/boot/kiosk.conf`)

Before the first boot you can't reach the web UI (no network yet). Put a
plain INI file named **`kiosk.conf`** on the FAT32 `/boot` partition — it is
picked up automatically at every boot until it has been applied successfully,
then archived to `/var/lib/kiosk/provisioned/`. Any failed section leaves the
file in place so it retries on the next boot.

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

## 📚 Design notes & references

- Chromium `--kiosk` + process watchdog — pattern from **minimalKioskOS** and
  **pikiosk** (crash-recovery loop).
- Debian-based reliability focus, forced display resolution — **AnotterKiosk**.
- Admin UI on port 8080 — **pikiosk**; ours is dependency-free Python stdlib.
- Crash-loop guard bounds (5 restarts / 300 s → cooldown), no-blank display,
  and preserved recovery consoles follow the `linux-kiosk-setup` skill guidance.
