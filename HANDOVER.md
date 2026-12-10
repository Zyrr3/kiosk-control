# HANDOVER — Kiosk Control

A note for picking this project up cold. Written so another agent doesn't need
the full session transcript. Last updated 2026-12-10, version **2.6.11**.

## What this is
Kiosk Control = an installer + web admin panel that turns an existing Debian box
(Raspberry Pi 3/4/5 arm64, or an x86-64 PC/VM) into a self-booting fullscreen
browser kiosk. This repo ships the installer and panel; **it is not its own OS.**
Browser is **Thorium** by default (Chromium fallback). Admin panel on port **8080**
with a left-sidebar UI.

Repo: https://github.com/Zyrr3/kiosk-control (public)

## How a device boots and runs
1. LightDM autologin user `kiosk-auto` -> kiosk session -> `kiosk-launch.sh`.
2. `kiosk-launch.sh` resolves the browser binary (Thorium -> Chromium), applies
   xrandr multi-monitor settings, then launches Chromium in `--kiosk` mode with
   `--user-data-dir=/run/chromium-profile` (see SD-wear section).
3. `kiosk-admin.py` = stdlib HTTP server on :8080 (panel + API).
   `kiosk-scheduler.py` enforces display auto-off/on and auto-reboot timers.
   `kiosk-idle.py` returns the browser to its home URL after inactivity.
   `kiosk-watchdog` crash-guards the browser (5 restarts / 300s -> reboot last).

## Key files
- `rootfs/usr/local/bin/kiosk-admin.py` — the whole panel/API + self-update engine.
  Edit here for backend and most UI logic.
- `rootfs/usr/local/bin/kiosk-launch.sh` — Chromium launch flags + multi-monitor.
  Single source of truth for browser flags (exported to the idle wrapper).
- `rootfs/usr/local/bin/kiosk-scheduler.py` — display/power timers.
- `rootfs/etc/kiosk/config.json` — single source of truth for all settings
  (auth hash, kiosk url/display/system/updates/selfupdate sections).
- `install-kiosk.sh` — universal installer for existing Debian (arm64 + amd64).

## Self-update mechanism (important to understand)
The in-GUI "check for updates" pulls from GitHub `main` via the `SU_FILES` manifest
in kiosk-admin.py (~L206): admin.html/css/ui.js, about/demo pages, boot/splash
images, fonts, kiosk-admin.py, kiosk-scheduler.py, kiosk-idle.py, kiosk-launch.sh,
and tmpfiles.d/chromium-kiosk.conf. Each file is downloaded, backed up as
`.bak.<ts>`, atomically swapped, then services restart. Python files are
`py_compile`-checked before commit; kiosk-launch.sh's exec bit is re-fixed
(raw.githubusercontent serves 0644).

**Version detection does NOT use GitHub release tags.** It reads the `#abt-version`
pill in about.html (from raw githubusercontent) and compares it to
`config.json system.version`. "Commits ahead" walks branch HEAD vs the on-device
COMMIT marker. So to make an update appear: bump config.json version, or push
commits. Two channels: **beta** applies every commit; **stable** is version-gated.

## Reboot requirements (FLAGGED — user explicitly asked to be told)
- `/run/*` dirs exist only after boot. Chromium's profile dir `/run/chromium-profile`
  is created by `systemd-tmpfiles` at boot AND re-created immediately by the updater
  (`systemd-tmpfiles --create`, runs as root during apply). Therefore:
  - **Fresh install / reinstall -> reboot once** so `/run/chromium-profile` exists
    before LightDM launches the browser. Without it Chromium cannot launch.
  - **In-GUI self-update -> no reboot needed**; the updater creates the dir at apply
    time, so the next browser launch already uses RAM.
- journald `Storage=volatile` takes effect on systemd-journald restart or reboot
  (reboot is simplest).
- Rule of thumb: any change touching `/run/*` needs a boot on a fresh device; a
  running device avoids that because the updater creates dirs at apply time.

## SD-card wear reduction (recent work — 4 commits, all pushed + zipped)
Goal: minimize persistent writes to the SD card. Done:
1. journald `Storage=volatile` (+RuntimeMaxUse=32M) — all logs in RAM, none on card.
   (`rootfs/etc/systemd/journald.conf.d/kiosk.conf`; shipped by installer ~L579.)
2. Chromium **whole profile** -> `/run/chromium-profile` (RAM). Cache, cookies,
   history and LocalStorage stop writing to the card. Keeps
   `--disk-cache-size=268435456` (256 MiB bound, now inside the RAM profile). Safe
   because a kiosk isn't logged in anywhere — nothing needs to persist across reboot.
3. `/etc/tmpfiles.d/chromium-kiosk.conf` pre-creates `/run/chromium-profile` at boot
   (mode 1777, world-writable; /run is not writable by the kiosk user directly).
   Shipped by installer AND via the self-update manifest; updater also runs
   `systemd-tmpfiles --create` at apply time.

Related: kiosk-launch.sh already passes Chromium `--disable-logging`.

## Build & release process (how to ship a change)
1. Make code changes.
2. **Stage first, then build the zip:** `git add -A` BEFORE running the builder — it
   uses `git ls-files`, so new/untracked files are excluded if not staged yet.
   (`python .examples/build_zip.py` -> kiosk-full-YYYYMMDD.zip from tracked files;
   skips *.zip.) A past mistake built the zip before staging a new file, shipping a
   launcher flag without its tmpfiles.d drop-in — verify contents after building.
3. Commit + `git push origin main`.
4. Annotated tag v2.6.x on HEAD: `git tag -f v2.6.x HEAD && git push --force origin refs/tags/v2.6.x`
   (the MCP cannot move tags).
5. Create/update the GitHub Release via **REST API + $GITHUB_TOKEN** — the GitHub
   MCP can only READ releases, not create them or upload assets.

## Credentials & devices
- SSH: user `kiosk`, sudo password `naXa98eb`. Admin panel default password `kiosk`
  (PBKDF2-SHA256 hash in config.json). Autologin user is `kiosk-auto`.
- Work devices (trixie): end in **.71** and **.89**. Home testing via WSL3/QEMU.
- GitHub repo: https://github.com/Zyrr3/kiosk-control (public). Release asset lives at
  `.../releases/download/v2.6.x/kiosk-full-YYYYMMDD.zip`.

## Gotchas learned this session
- **Zip build order:** `build_zip.py` uses `git ls-files`, so `git add -A` the new files
  BEFORE running it, or you ship a change missing its supporting file. Always verify zip
  contents after building.
- **GitHub MCP is read-only for releases.** Creating releases / uploading assets / moving
  tags must be done via REST API + `$GITHUB_TOKEN`. Moving a tag: `git tag -f v2.6.x HEAD &&
  git push --force origin refs/tags/v2.6.x`.
- **Version detection ignores GitHub release tags.** It compares the `#abt-version` pill in
  about.html (served from raw.githubusercontent) against `config.json system.version`, and
  "commits ahead" walks branch HEAD vs the on-device COMMIT marker. To make an update show:
  bump `config.json system.version` or push commits.
- **Self-update re-fixes exec bits:** raw.githubusercontent serves files as 0644, so the
  updater re-chmods kiosk-launch.sh after swap. Don't rely on git's mode alone post-update.

## Fixed in 2.6.10 (audit pass)
- **Display power schedule unreliable** — FIXED: `kiosk-scheduler.py` now blanks via
  firmware (`vcgencmd display_power`) as mechanism 0, verifies actual state by read-back
  (vcgencmd + xset DPMS + DRM connector), and retries until confirmed instead of advancing
  its last-state marker blindly. Turn-display-on overrides off.
- **System updates tab empty/misleading** — FIXED: the status endpoint self-heals by kicking
  off one background `apt-get update` when lists have never been refreshed this boot, and a
  successful refresh invalidates the upgradable cache. (The old env-var quoting crash was
  fixed earlier.)
- **Auto-reboot after system upgrade** — NEW: after `apt-get upgrade`, if
  `/var/run/reboot-required` exists the machine reboots automatically after 10 s (no prompt).
- **Splash XSS/open-redirect hardening** — FIXED: `/splash?url=` now rejects quotes, angle
  brackets, backticks and backslashes, then JSON-escapes the value before embedding it in
  any template's JS string.
- **Wi-Fi SSID argument injection** — FIXED: `wifi_connect` rejects empty/oversized SSIDs and
  leading `-` before they reach nmcli.

## Fixed in 2.6.11
- **Boot splash force-handed over to an unreachable URL** — FIXED: the splash used to
  navigate to the kiosk page ~30 s after boot even when the site had never answered, which
  landed on Chromium's `ERR_INTERNET_DISCONNECTED` dino page that then sat on screen for
  minutes (observed on .89 where Wi-Fi association was AP-rejected for ~5.5 min post-boot).
  Both splash templates now keep showing the splash with a "Waiting for connection…" status
  until the site actually answers; only a 10-minute hard cap forces a handover.

## Device config: Wi-Fi BSSID pinning (2026-12-10)
Both kiosks (.71, .89) had their `netplan-wlan0-2015` profile pinned to the strongest
2.4 GHz AP (`bssid: "0C:80:63:A0:AA:7A"`, 2437 MHz) in `/etc/netplan/90-NM-58f6f5b5-*.yaml`
(backups saved as `*.bak-2.4g-test`). Reason: the AP repeatedly rejected .89's association
attempts on 5 GHz (`status_code=16`, up to 14 rejects / 5.5 min), delaying kiosk availability
after reboot. After pinning, both devices associate on the first attempt (0 rejects,
~11–12 s from boot to Wi-Fi). Trade-off: no roaming — fine for fixed kiosks.

## Open backlog (next work — not yet done)
- **Auto-update for GitHub commits:** selectable check interval + auto-install (config fields
  exist; UI/scheduler not wired yet).
- **Updater UX** still feels off to the user despite iterative redesigns.

## Quick rebuild checklist (any change)
1. Edit code.
2. `git add -A` (before building the zip!).
3. `python .examples/build_zip.py`.
4. Commit + `git push origin main`.
5. `git tag -f v2.6.x HEAD && git push --force origin refs/tags/v2.6.x`.
6. Update/create GitHub Release via REST API + `$GITHUB_TOKEN`; upload the zip, deleting any
   old asset at the same download URL first.
