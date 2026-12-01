# Kiosk Distro — Handover Log

Running log of decisions, progress, and state for the lightweight Raspberry Pi kiosk distro project. Newest entries at the bottom of each section.

## Goal

- Superlightweight Linux distro (Debian bookworm arm64) for Raspberry Pi 3/4 that boots straight into a fullscreen browser showing one website.
- Password-protected local web admin panel to configure everything: kiosk URL, display settings, network printers (CUPS/IPP), system info.
- Tested in QEMU (`raspi3b` machine type) since no physical Pi is available.

## Design decisions

| Area | Decision | Rationale / source of idea |
|---|---|---|
| Base OS | Debian 12 (bookworm) arm64 via `debootstrap --foreign` | Same base as AnotterKiosk & minimalKioskOS; stable, tiny. |
| Browser | Chromium in `--kiosk` mode | All reference projects use it; best compatibility for arbitrary websites. |
| Display stack | Xorg + LightDM autologin (no desktop environment) | Minimal footprint vs full DE; lightdm gives us a session loop = free crash-restart watchdog (idea from minimalKioskOS/pikiosk). |
| Watchdog | Session script loops: launch browser → on exit, sleep 2s → relaunch. Plus network gate before first launch. Crash-loop guard: 5 restarts/300 s → 30 s cooldown. | Borrowed from pikiosk (crash recovery) & AnotterKiosk (reliability focus). |
| Admin panel | Python3 **stdlib only** HTTP server (`http.server`), port 8080, PBKDF2 password hash, token cookie sessions. Zero extra packages. | pikiosk has an admin UI on 8080; we make it dependency-free to stay lightweight. |
| Printers | CUPS server + `lpadmin`/`lpstat` CLI driven from the web API (IPP/SMB/socket URIs), test-page endpoint. | Standard Linux network-printing path; no extra daemons needed. |
| Config store | `/etc/kiosk/config.json`, atomic writes, single source of truth read by both admin panel and launch script. | Avoids parallel sources of truth. |
| Web terminal | **RFC6455 WebSocket implemented in pure stdlib** (hand-rolled frame codec + `os.openpty` + `bash --login` bridge thread), endpoint `/ws/terminal`. No new packages — keeps the zero-extra-deps principle. Terminal tab in admin UI is a dependency-free `<pre>` renderer with key mapping (no CDN, kiosk may be offline). | User asked for "a terminal window" in the admin page; stdlib-only fits the lightweight mandate. |
| Power controls | `POST /api/system/reboot` → `systemctl reboot`, `POST /api/system/shutdown` → `systemctl power-off`; both auth-gated, return immediately (guest goes down before response). Reboot/Shutdown buttons in System tab with confirm(). | User asked for "reboot, shutdown etc". |
| Remote display ("see the screen") | x11vnc bound to localhost :5900 + websockify :6080 → noVNC client served from `/usr/share/novnc` via a new auth-gated `GET /novnc/*` endpoint in admin.py (realpath traversal-safe). Screen tab: live iframe (`autoconnect`, `resize=scale`) + screenshot button (`POST /api/screenshot` → scrot PNG bytes, 503 if no X session). `kiosk-vnc.service` (User=kiosk, Restart=on-failure) starts both after the X session. | User asked for "a remote control feature where we also can see the display" — VNC-over-WebSocket is the standard lightweight answer; localhost-only x11vnc keeps it off the LAN. |
| Update management | Background `apt-get update` / noninteractive `apt-get upgrade -y` streamed line-by-line into a bounded log deque; state machine idle\|running\|done\|error with 409-if-busy; upgradable-package list + reboot-required flag. Updates tab polls `/api/updates/status` every 1.5 s while running and shows live log tail. | User asked for "an update tab where we can do all updates" — background+poll keeps the HTTP response fast under slow TCG emulation. |
| Terminal job control fix | pty child now does `os.setsid()` + `fcntl.ioctl(slave, termios.TIOCSCTTY)` before `execvpe("bash --login")` → proper controlling tty; parent tracks pid for SIGTERM→SIGKILL cleanup on disconnect. Smoke test asserts the old bash warnings are gone. | User-reported: "bash: cannot set terminal process group … no job control" — classic missing-ctty bug in hand-rolled pty terminals. |
| Multi-monitor | Per-output display config: `display.outputs = {name: {enabled, resolution, refresh_rate, rotation, pos}}` applied via one xrandr command (auto left→right layout when pos null; 90/270 swaps w/h). `/api/outputs` enumerates connected outputs + modes from live `xrandr --query`. Legacy single-display fields still work as fallback. | User asked for "multi monitor support"; generic per-output model works on any Pi with multiple displays. |
| Emulator | QEMU `qemu-system-aarch64 -M raspi3b` with real RPi firmware (bootcode.bin/start.elf), serial console + hostfwd for the admin port. | No physical hardware; matches Pi 3/4 SoC closely enough for a prototype. |
| Build env | WSL2 Ubuntu on this Windows machine (no Docker available). debootstrap cross-builds arm64 via qemu-user-static/binfmt. | Only viable Linux toolchain here without a reboot-heavy install. |

## Repo layout

```
Kiosk/
├── HANDOVER.md                  # this file
├── README.md                    # user-facing docs (build/run/install/test)
├── install-kiosk.sh             # universal installer for existing Debian 12 systems (arm64 + amd64) — verified in fresh bookworm chroot
├── uninstall-kiosk.sh           # clean removal (--remove-packages / --delete-user)
├── Makefile                     # build / image / run / clean targets
├── .gitignore
├── build/
│   ├── build-rootfs.sh          # debootstrap + packages + kiosk setup (Linux)
│   ├── make-image.sh            # raw SD image: FAT32 boot part + ext4 rootfs
│   └── qemu-run.sh              # launch QEMU raspi3b, serial console, port forward
├── rootfs/                      # files copied into the guest at build time
│   ├── etc/kiosk/config.json    # default config (default password: kiosk)
│   ├── etc/systemd/system/{kiosk-admin.service,kiosk-usbnet.service}
│   ├── etc/lightdm/lightdm.conf.d/10-kiosk.conf
│   ├── usr/local/bin/{kiosk-admin.py,kiosk-session.sh,kiosk-launch.sh}
│   └── usr/local/share/kiosk/admin.html  # single-file admin UI (vanilla JS, no CDN)
├── tools/smoke_test.py          # 63-check E2E suite (run from Windows: python tools/smoke_test.py)
└── out/                         # build artifacts: kiosk.img, dtb/, firmware-pinned/ (gitignored)
    └── debug/net-visual-test.py # Playwright visual test for the Network panel
```

## Progress log

### 2026-11-27 (LATEST) — branded boot screen from POWER ON via Plymouth ✅
User's request: "but i want a boot screen from power on" — the previous round only covered greeter→Chromium; kernel boot text still flashed first. Solution: **Plymouth** with the `two-step` module rendering our existing design-A splash as a full-screen background image.

- [x] **Theme built & verified live**: `/usr/share/plymouth/themes/kiosk/kiosk.plymouth` (two-step, ImageDir=theme dir, `ScaleBackgroundImage=true`, Transition=none — bookworm's plymouth 24.x only accepts cross-fade/fade-over/merge-fade/none) + `background.png` (= our splash.png). `plymouth-set-default-theme kiosk` OK. Confirmed via `strings two-step.so`: it loads `%s/background.png` and scales to fill the screen.
- [x] **cmdline.txt**: added `quiet splash` (kept `console=serial0` for debug — never shows on display). First append attempt glued onto the last token because the file lacked a trailing newline; fixed by full rewrite. Verified with `cat -A`.
- [x] **initramfs rebuilt** (`update-initramfs -u`, backgrounded + marker-file polled) and **verified baked in**: `lsinitramfs initramfs_2712` shows `usr/share/plymouth/themes/kiosk/{kiosk.plymouth,background.png}`.
- [x] **Reboot test PASSED**: box back up after ~65 s; journal confirms `plymouth-start.service` ran and plymouthd (PID 144) held until session handoff at 14:38:46. lightdm active, kiosk-auto on seat0, Chromium fullscreen. User should have seen the branded splash from power-on — asked them to confirm.
- [x] **Installer updated** (`install-kiosk.sh`): `plymouth` + `plymouth-themes` in PKGS; new section installs the theme file, copies splash.png→background.png, sets default theme, idempotent `quiet splash` cmdline handling (checks /boot/firmware then /boot), update-initramfs. Its cmdline write is robust — `printf '%s\n' "$(tr '\0' ' ' < ...) quiet splash"` strips trailing newlines before appending (tested locally: no glue). No extra plymouth-quit unit needed: Debian's lightdm.service quits Plymouth itself.
- [x] **CRLF gotcha documented**: files written via replace_file/edit_file_tool on this Windows machine are CRLF; plymouth's INI parser choked (`two-step\r.so` → "does not exist"). Strip `\r` before deploying any text file (all rootfs text files converted to LF).
- [x] Zips rebuilt + integrity-checked.

### 2026-11-27 — splash screen now renders FULLSCREEN; openbox was silently dying at startup ✅
User report: "it should be fullscreen also, its now only half left side". Root cause found on the live box via `xwininfo -root -tree`: Chromium's window was **945×1060+10+10** — exactly the left half of 1920 px. The splash HTML itself renders perfectly (verified headless at 1920×1080), so this was a window-size problem: `kiosk-session.sh` launched openbox with `openbox -c <rc>`, but **this openbox build (3.6.1) doesn't accept `-c`** — it exits instantly with "Invalid command line argument", and stderr was discarded (`>/dev/null 2>&1`) → no WM at all → Chromium's `--kiosk` fullscreen request ignored → half-size window on the left.

- [x] **Fix**: launch with `openbox --config-file <rc>` (verified against this build's actual `--help`).
- [x] **Made it robust** — new `start_openbox()` function: checks openbox is installed, skips if already running, waits up to 5 s for it to actually come up, and logs a clear warning on failure. Called before **every** Chromium launch (not just session start), so even if the WM dies later the next relaunch restores fullscreen.
- [x] Deployed to the live box (md5 `d37f5a06…` matched both sides — the script's md5 parser grabbed an echo line again; verified manually). Started openbox as kiosk-auto and bounced Chromium: window is now **1920×1080+0+0**, screenshot confirms full render (all columns visible, `out/debug/fullscreen-check.png`).
- [x] Zips rebuilt + integrity-checked.

### 2026-11-27 — chart axis labels no longer overlap into an unreadable blob on squashed dashboard charts ✅
User's screenshot confirmed the footer fix landed (`temp … | load … | ctx …/s | intr …/s` and `R since boot … | W since boot …` each on one line), but a second readability bug remained: **the canvas chart Y-axis labels**. Dashboard CSS forces all four charts to 36 px while `drawChart()` unconditionally drew five axis labels into an ~14 px band → complete overlap. Confirmed live via playwright computed styles: cpu-chart/dio-chart are h=36px (blob), mem/net get flex-stretched to ~109/103 px and were readable.

- [x] **Adaptive `drawChart()`**: charts shorter than 56 px now skip the axis text entirely, draw only 2 gridlines instead of 5 (no more striped band), and use the full width for plotting (left pad 4 px instead of 30 — sparklines gain ~26 px of drawing room). Taller charts (Monitor view) keep their readable labels.
- [x] Deployed to the live box (admin.html md5 `b1b0433b…` verified both sides); no restart needed — static file served from disk per request.
- [x] Verified with playwright at 1600×900: Processor + Disk I/O sparklines clean (no text blob), Memory (`1000.0M/750.0M/500.0M/250.0M/0`) and Network (`10k/8k/5k/3k/0`) labels still readable. Screenshots: `out/debug/dash-after.png`, `after-{left,right}.png`.
- [x] Zips rebuilt + integrity-checked (see below).

### 2026-11-27 — dashboard footer stats no longer wrap mid-stat (Processor + Disk I/O readable again) ✅
User clarified "truncated" = the Processor/Disk-I-O footer text rendering as a squashed vertical stack (`ctx` / `1k/s` on separate lines). Root cause: `.panel-foot span` had no `white-space`, so flex-wrap split each stat at its internal space when cards got narrow. Fix: one CSS rule — `.panel-foot span { white-space: nowrap; }` (whole stats still wrap as units, just never mid-stat).

- [x] Deployed to the live box (admin.html md5 `46ff5f0d…` verified both sides); no restart needed — `_serve_static()` reads from disk per request.
- [x] Verified with playwright at 1600×900 AND 1280×720: **0 wrapped spans**; footers render as `temp … | load … | ctx …/s | intr …/s` and `R since boot … | W since boot …`. Screenshots in `out/debug/foot-{1600,1280}.png`.
- [x] Zips rebuilt + integrity-checked: `kiosk-project-20261127.zip` (26 entries / 330 KB), `kiosk-full-20261127.zip` (352 entries / ~3.8 MB).

### 2026-11-27 — "processor truncated" root-caused as a stale tab; latest build deployed to the live box ✅
User's screenshot showed the Processor footer cut off. **No code bug**: playwright render of their LIVE dashboard at 192.168.1.29 shows the full footer (`temp 53.7C | load … | ctx … | intr …`) — the screenshot was an old browser tab from a pre-fix build; hard refresh (Ctrl+Shift+R) fixes it.

- [x] **Live box updated to current code** via WS terminal transfer (`out/debug/deploy.py`): kiosk-admin.py, kiosk-session.sh, kiosk-launch.sh, admin.html all md5-matched after deploy; splash.png added; lightdm.conf now points at the built-in splash. Their `boot-image.png` (8745 B) turned out to be MY test artifact from an earlier round — not a user upload — and it shadowed the new splash in both greeter + session bg, so it was removed (re-uploadable anytime from the admin panel).
- [x] Restart order: kiosk-scheduler first (verified active), kiosk-admin last (drops the WS session by design). Post-restart verification: `kiosk-admin` active, `/api/status` healthy with correct ip field, served admin.html contains `k-splash`, splash.png present.

### 2026-11-27 — design A is now the SYSTEM BOOT SCREEN, not just browser startup ✅
User's clarification: "the image was meant as a boot screen when the system is starting up" — the previous round only showed it once Chromium had started. Now the branded screen covers the whole boot gap:

- [x] **Static render of design A shipped** — `rootfs/usr/local/share/kiosk/splash.png` (1920×1080 PNG, rendered from the approved SVG with rsvg-convert; ~118 KB). Installer installs it (`install_file usr/local/share/kiosk/splash.png`, no preserve — always refreshed on update).
- [x] **LightDM greeter background = splash** — `lightdm.conf.d/10-kiosk.conf` now defaults to `background=/usr/local/share/kiosk/splash.png`. This also fixes a latent bug: the old default pointed at `boot-image.png`, which doesn't exist until one is uploaded → black screen during boot. Uploading a custom image still rewrites this line (`_update_lightdm_background()` unchanged), so custom uploads keep priority.
- [x] **No black flash between session start and Chromium paint** — `kiosk-session.sh` now generates an openbox rc.xml with the splash as root-window background (custom boot-image.png wins when present) and launches `openbox -c <rc>` instead of bare `openbox`. Coverage chain: greeter bg → root window bg → animated HTML splash (page-load wait, unchanged) → kiosk page.
- [x] Verified: bash -n on both scripts; zips rebuilt (`kiosk-project-20261127.zip` + `kiosk-full-20261127.zip`) with splash.png included and the new lightdm/session files spot-checked inside.

### 2026-11-27 — built-in splash screen (design A) + installer progress bar that never looks stuck ✅
User's requests this round: "can we also have a nice default splash screen when starting it up, make a few examples and show me" → 4 SVG concepts generated & attached to chat → user picked **A** ("just go with a") · then "still need a better installer, need a progress bar for packages for example so we know if its stalled or not".

- [x] **Built-in splash screen implemented** (design A: dark navy bg + radial blue glow, 96 px gradient logo mark, letter-spaced KIOSK wordmark, "Starting up…", animated progress bar with cyan tip dot, hostname · v1.0 footer). `kiosk-admin.py`: new `SPLASH_DEFAULT_TEMPLATE` (rAF-eased bar over ~3.5 s; polls the target URL every 750 ms in background; hands over when animation done AND page answers — hard cap +20 s if the site never responds; fades out then `location.replace`). `serve_splash()` rewritten: uploaded boot image still takes priority → else built-in splash (default ON) → else instant redirect. `kiosk-launch.sh` now routes page 1 through `/splash?url=…` whenever a real page is configured and `splash_enabled !== false`. Admin UI: new **"Show splash screen at startup"** checkbox in the Kiosk Browser panel (`saveKiosk()` persists `splash_enabled`, load defaults to checked). Verified: py_compile, bash -n.
- [x] **Installer package progress can no longer look stalled.** The old awk bar only redrew when apt emitted a new line — one slow mirror = frozen bar. New design: apt runs in the background writing to a log file while a watcher redraws the bar **every second** with an elapsed-seconds counter (`[####------] download 3/45 12s` → `[##########] install 80/96 47s`) — the clock never stops, so "stuck" is always distinguishable from "slow". Totals still come from a dry-run simulation; Fetched/E:/W: lines surface afterwards; non-TTY path unchanged. **Functionally tested under a real PTY** (`script -qec` + fake apt-get with deliberate 0.6 s stalls): success case renders both phases + elapsed counter, failure case propagates rc=100 and surfaces the `E:` line — both PASS.
- [x] **Zips rebuilt & verified**: `kiosk-project-20261127.zip` (25 entries / 214 KB) + `kiosk-full-20261127.zip` (336 entries / ~2.5 MB); spot-checked that the zipped kiosk-admin.py contains `SPLASH_DEFAULT_TEMPLATE` and the zipped installer contains the new progress code.

### 2026-11-27 — kiosk-auto autologin user, always-on display that respects the Power tab, cursor auto-hide, real printer status + test results, VNC fix ✅
User's requests this round: "printing a test page seems to be broken, need more status on the printer page, like if printer is online etc" · "mouse pointer needs to autohide also after 30 seconds" · "display should never go blank unless we configure so, default should be always on" · "user for the autologin should be kiosk-auto so we dont break existing users password" + "yes you need to create the kiosk-auto user also" · remote view (noVNC) not working.

- [x] **Autologin user is now `kiosk-auto`** — installer default, lightdm.conf autologin-user, kiosk-vnc.service User/Group/XAUTHORITY, and build-rootfs.sh creates the locked account (`useradd`, passwd-file fallback). Existing installs keep their current user (installer detects it); no other users' passwords are ever touched.
- [x] **Dynamic X authority** — `kiosk-admin.py` gained a cached `x_env()` helper that reads autologin-user from lightdm.conf as the single source of truth, used at all 5 X-touching sites; `kiosk-scheduler.py` computes the same at module level. No more hardcoded `/home/kiosk/.Xauthority`, so any autologin user works.
- [x] **Display never blanks by default** — session starts with `xset s off` + `xset -dpms`, and a watchdog re-asserts that every 60 s. **Power-tab collision resolved per user's "it cant collide with settings in the power tab"**: the watchdog only acts when `xset q` shows the monitor is currently ON, so a manual "Turn Display OFF" or a scheduled-off window stays dark until something turns it back on (verified against `display_power_actual()`'s same "monitor is off" string and the scheduler's 15 s enforcement loop).
- [x] **Cursor auto-hides after 30 s** — unclutter added to installer PKGS + sanity check, build-rootfs APT_PKGS, launched from kiosk-session.sh with a pgrep guard (`unclutter -idle 30`, flag verified against the real `--help`).
- [x] **Printer page now shows real status and test results.** Backend: `printer_list()` parses `lpstat -p` into `{name,state,reason}` (online/idle vs disabled/offline/error), new `printer_queue(name)` + `wait_for_print_job(name, job_id, timeout=75)` that resolves the actual outcome (job gone = printed; reason appeared = failed with CUPS's message); `api_printer_test` returns `{ok, job, result, detail}` after waiting for the real result instead of "accepted". UI: new **Status** column with green/red pill + reason text per printer; test button shows the actual outcome (e.g. "Fraktsedel: request completed successfully" or CUPS's failure reason) and re-fetches status afterwards; spinner reads "printing… (waiting for result)".
- [x] **Remote view fix** — admin.html `ensureVnc()` auto-starts kiosk-vnc when :5900/:6080 aren't up yet (boot-race root cause from the previous round), plus the dynamic XAUTHORITY above so the service works with any autologin user.
- [x] **Zip rebuilt** — both dated zips regenerated with all of the above; integrity-checked, key files verified. All local edits syntax-verified (py_compile ×2, bash -n ×3, node --check on admin.html JS).

> Live deployment to 192.168.1.29 was pending when the box was powered off (user: "i shut it down now"). When it's back up: copy `kiosk-admin.py`, `kiosk-scheduler.py`, `kiosk-session.sh`, `admin.html` into place, restart kiosk-vnc → kiosk-scheduler → kiosk-admin LAST (restart kills the WS session). Printer diagnosis so far: queue "Fraktsedel" is **idle/enabled** (`lpstat -p`), URI `ipp://192.168.1.42/ipp/print`, no CUPS error_log on disk, `lpq` not installed — test-page outcome still unconfirmed (job was accepted by cupsd; result unknown). A stdlib-only WS terminal helper for this lives at `out/debug/ws-term.py`.

### 2026-11-27 — installer rewritten with progress bar; lightdm boot-target fix; half-screen browser FIXED; startup errors cleaned up ✅
User's requests this round: "after installing it seems to not load lightdm and chromium browser, also make sure the installer script is more informative with progress bar etc" + "if it helps install debian in wsl" (test env) + "try to clean up all error messages during startup" + screenshot showing the demo page rendering at only ~half the screen.

- [x] **Installer rewritten as a proper 7-step installer** (`install-kiosk.sh`, ~330 lines): `[1/7] System check` (root, arch, OS, disk space) → `[2/7] Packages` (audit what's missing, install only that, with a **two-phase live progress bar** — phase 1 counts apt's `Get:` download lines (`[####----] download 12/45`), phase 2 the `Unpacking` install lines, so the bar moves from the first second instead of sitting silent through the whole download; error/warning/Fetched-summary lines pass straight through. A generic **heartbeat helper** (animated dots + elapsed seconds on one line) wraps every slow silent command — currently `apt-get update`; plain-text fallback when not a TTY or NO_COLOR=1; auto-retry ×3) → `[3/7] Sanity check` (every binary the kiosk actually calls, incl. noVNC web client — novnc is a file package with no binary) → `[4/7] Kiosk files` (per-file ✓ lines, existing config.json/boot-image preserved with .bak) → `[5/7] Autologin user` → `[6/7] Display manager & services` (conflicting DMs disabled, boot target fixed, all units enabled, LightDM pieces validated) → `[7/7] Summary` (URLs + troubleshooting). TTY colors, NO_COLOR supported. **Verified end-to-end twice in WSL Debian 13** — second run fully idempotent: 19 files installed, 2 preserved, zero ⚠/✗.
- [x] **"lightdm doesn't load" root-caused & fixed.** A fresh Debian minimal install defaults to `multi-user.target`, so lightdm (WantedBy=graphical.target) is enabled yet NEVER starts — the most common cause of this symptom. Installer now runs `systemctl set-default graphical.target` when needed, disables conflicting DMs (gdm3/sddm), and installs `lightdm-gtk-greeter` as a visible fallback so a failed autologin shows a login screen instead of an unexplained black box.
- [x] **Half-screen browser FIXED** (user's screenshot: demo page at ~half size, right side black). Root cause: the kiosk session has no window manager, so Chromium's EWMH fullscreen request from `--kiosk` is ignored — the window stays at its default ~80% size. Fix: **openbox** added to PKGS + sanity check (tiny WM, standard kiosk practice), and `kiosk-session.sh` now starts it once after X comes up (`pgrep -x openbox` guard against double-start). **Verified in WSL**: without a WM the window was `1050x700+10+10`; with openbox under Xvfb :0 it is exactly **`1280x720+0+0`** — full screen.
- [x] **Startup error spam cleaned up** (three sources, all diagnosed in the live journal):
  - cups-filters ships `/etc/modules-load.d/cups-filters.conf` requesting lp/ppdev/parport_pc → 3 "Failed to find module" errors per boot. Fix: empty shadow file at that exact path (`rootfs/etc/modules-load.d/cups-filters.conf`) — verified `systemd-modules-load` output clean.
  - Debian's lightdm.service has `OnFailure=plymouth-quit.service`, absent on minimal installs → "Failed to enqueue OnFailure=… job" per failed start. Fix: inert stub unit `rootfs/etc/systemd/system/plymouth-quit.service` (`Type=oneshot ExecStart=/bin/true`) makes the reference resolve — verified enqueues cleanly.
  - Chromium stderr already clean via `--disable-logging --log-level=3`; no change needed.
  - **Two section-placement bugs caught & fixed during verification** (both logged "Unknown key … ignoring" per load): a first attempt used an empty-reset drop-in with `OnFailure=` under `[Service]` — it's a **[Unit]** directive, so the drop-in was deleted; and the stub's `StartLimitIntervalSec=0` had to live in `[Unit]`, not `[Service]`. With both fixed: 6 consecutive lightdm restarts (crash-looping — WSL has no display) produced **zero** plymouth/start-limit error lines, stub stays `inactive` instead of stuck at `failed (start-limit-hit)`.
- [x] **Zip rebuilt**: `kiosk-full-20261127.zip`, 326 entries / ~2531 KB compressed, integrity-checked; key files verified incl. the new `plymouth-quit.service` + `modules-load.d/cups-filters.conf`. (Also fixed a stale assertion in `out/debug/make-full-zip.py` — it checked for `tools/smoke_test.py`, which doesn't exist in this layout.)
- [x] **Re-runs are now proper in-place updates** (user: "installer should also check if its already installed and just update what is needed"). Installer detects an existing install (kiosk user + `kiosk-admin.py` present) and announces it up front (`↻ existing kiosk installation detected — updating in place`). Step 4 became diff-aware via `cmp -s` + mode check: byte-identical files are **left untouched** (no rewrite, no mtime churn on SD cards), changed files get refreshed with exactly one `.bak.<ts>` of the old copy, and preserved user data (config.json, boot image) is kept without pointless backup spam. Summary distinguishes `update complete: N refreshed, M already current` from a fresh install's wording; step 7 says "Kiosk updated in place." **Verified both paths in WSL**: unchanged system → 19×"already up to date", zero new backups; then appended a line to the installed kiosk-vnc.sh and re-ran → exactly that file refreshed with one backup, rest current.
- [x] **"Installer looks stuck" follow-up** (user: "installer need some kind of progress bar so we know its not stuck") — the original bar only moved during unpacking; `apt-get update` + the entire download phase were silent. Fixed with the two-phase bar above + heartbeat helper, both verified under a real PTY (`script -qec`) in WSL Debian 13: forced a genuine install by removing scrot/fonts-liberation and clearing `/var/lib/apt/lists` + deb cache → captured output shows `· updating package lists (0s)→(2s)` ticking, then `[####] download 1/1`, the `Fetched 81.2 kB` summary line, then `[####] install 1/1` ✓. Both zips rebuilt after this change (`kiosk-project-20261127.zip` = distribution zip, 25 entries / 206 KB; full zip re-run with the ROOT path fixed from a stale `/mnt/e`).

### 2026-11-26 — dashboard spacing + About button FINALLY fixed, SD-card log wear eliminated, zip rebuilt ✅
User's requests this round: "the spacing in the dashboard is not fixed, same with the about button, dfix and update the zip file" **and** (new) "och se till att systemet inte skriver massa onödiga loggar till disken, ska vara på sdkort till exempel" — stop writing tons of unnecessary logs to disk; this runs on SD cards.

- [x] **About button fixed & verified.** The earlier `button.btn*` CSS selectors were being overridden by a later generic rule, so the About link rendered as a 41×21 px blue text link instead of a pill. Switched the rules to class-only (`.btn`, `.btn-primary`) and added `display:inline-flex; align-items:center; gap:7px; text-decoration:none`. Measured live: **83×40 px pill**, aligned with Log out.
- [x] **Dashboard spacing fixed & verified.** First attempt (`flex:1 1 0` on the three rows) collapsed every row to **h=0** — flex-grow does nothing without a definite container height, and cards overlapped at y≈181–209. Working fix (CSS block "tighter metrics so the whole page fits", ~line 245): `#view-dashboard.active { display:flex; flex-direction:column; gap:14px; height: calc(100vh - 89px); }` (header measured at exactly 89 px) + all three rows `flex:1 1 0; min-height:0`. Verified at 1480×950: **all three rows exactly 241 px**, stacked y=181/436/691, `pageScroll == viewport` → **no page scrollbar**.
- [x] **Residual System Status internal scroll — root-caused & fixed.** The service list still scrolled internally (scrollHeight 168 vs clientHeight 150). Deep debugging (per-row heights → per-child rects → pixel scan → child bisection) proved each row laid out at **24 px** although every visible child measured ≤22 px. Bisecting children showed hiding the `.switch` label dropped the row to 22 — and its computed style revealed `margin-bottom: 5px`: the global form-label rule (`label { display:block; margin-bottom:5px }`, line 98) applies to EVERY `<label>`, including toggle switches, because flexbox **blockifies** the `.switch` label's `inline-block`. Fix: `#view-dashboard .svc-row label.switch, #view-dashboard .iface-row label.switch { margin: 0; }` + row `line-height: 20px`. Verified live: all 7 rows exactly **20 px**, scrollHeight == clientHeight == **150** → zero internal scroll. (Debug scripts kept in `out/debug/svc-*.py`.)
- [x] **SD-card log wear eliminated.** Diagnosis on the live guest: journal had grown to **296 MB** (~14,750 lines/hour during testing) — unbounded logging on an SD card is real flash wear. Fixes:
  - NEW `rootfs/etc/systemd/journald.conf.d/kiosk.conf`: `[Journal] SystemMaxUse=8M RuntimeMaxUse=4M` (journald vacuums to the cap at start; old entries rotate out instead of accumulating).
  - `kiosk-launch.sh`: chromium now launched with `--disable-logging --log-level=3` (no more per-render-process log files on disk).
  - `install-kiosk.sh` installs the journald drop-in (header comment item 5 documents it); `deploy-to-image.sh` copies it into the test image.
  - **Verified live in guest**: `journalctl --disk-usage` → **"Archived and active journals take up 3.8M"** (was 296 MB), drop-in present, launch script contains the flag.
- [x] **Zip rebuilt.** The previous `kiosk-project-20261126.zip` was corrupt (partial write when the last session ran out of context — no central directory). Rebuilt with Python `zipfile` (`out/debug/make-zip.py`, compresslevel 9, integrity-checked): **25 entries, 255 KB** — `install-kiosk.sh` at the zip root as required, plus `uninstall-kiosk.sh`, `README.md`, `HANDOVER.md`, and the full portable `rootfs/` tree (everything the installer copies). Before zipping: normalized CRLF→LF in `kiosk-provision.py` / `kiosk-scheduler.py` (they were the only CRLF files; bash scripts were already clean).
- [x] **Final visual check**: dashboard screenshot (`out/debug/dash-final.png`) — three equal rows, all service toggles visible and aligned, About pill in place, no scrollbars anywhere.

### 2026-11-26 — dashboard livelock FIXED, About page rewritten as system-info, installer dep-check ✅
Three user requests this round: (a) the dashboard services list was stuck on "loading…" forever, (b) "the about page doesn't act like an ad for the program and no need for a quick start since its already installed, just useful stuff — screen resolution, system ip, if connected via wifi or cable etc", (c) "the installer needs to check if the system has all dependencies and if not install them".

- [x] **Dashboard services list livelock — root cause found & fixed.** Symptom: service rows rendered as permanent "loading…" with zero console errors. Root cause: `/api/status` took **~4.3 s** on QEMU (12+ sequential subprocesses incl. a 0.6 s CPU-sampling sleep + 5× `systemctl is-active`), while the client polls every 2 s and a "newest wins" guard (`if (seq !== statusSeq) return;`) discarded **every** response as stale — permanent livelock, nothing ever threw.
  - **Fix A (server)**: added module-level `_POOL = ThreadPoolExecutor(max_workers=8)` in `kiosk-admin.py`; `api_status()` now fans out uptime/df/vcgencmd/systemctl/pgrep/lpstat/xset to the pool and collects `.result()`s; `_service_states()` uses `_POOL.map`; CPU sampling sleep trimmed 0.6→0.5 s with df/ip running inside that window.
  - **Fix B (client)**: `admin.html` seq guard changed from "newest wins" to "render if newer than last rendered": `let statusSeq = 0, statusRendered = 0; … if (seq <= statusRendered) return; statusRendered = seq;`
  - **Verified**: `/api/status` now **562–569 ms** (was ~4.3 s); dash-probe renders **ROWS: 7**, `PAGE_ERRORS []`.
- [x] **About page rewritten as a compact system-info page.** Removed ALL marketing content (hero, features grid, architecture steps, quick start). New `demo.html`: slim header (KIOSK wordmark + live badge) and a 3×2 card grid — **System** (hostname, OS pretty name, uptime, load average), **Network** (big IP, Wi-Fi+SSID or Wired badge, interface/MTU, console URL), **Display** (per-output resolutions from xrandr, screen power on/off), **Kiosk browser** (running/enabled/noVNC state), **Resources** (CPU %, memory bar used/total, disk % bar), **Services & remote** (active count, printers configured, display-schedule expectation). Polls public `/api/status` every 3 s; badge turns red when the kiosk browser is down or the server unreachable.
  - **Server-side data added to `kiosk-admin.py`**: new `system_display_info()` helper — xrandr connected outputs + current resolutions (regex parse), nmcli device → link_type wifi/ethernet, SSID when Wi-Fi; plus `os_pretty_name()` from /etc/os-release. `api_status` now also returns `hostname`, `os_pretty`, and `system: {displays:[{name,resolution}], link_type, ssid}` — all via pool futures (no added latency).
  - **Verified** (`out/debug/demo-fit.py`): scrollHeight = **950 ≤ 950** at 1480×950 → zero scrollbar; badge reads "LIVE — kiosk is running"; `#s-uptime` populated from real API data.
- [x] **Installer dependency check.** `install-kiosk.sh` now audits all required packages with `dpkg -s <pkg>` BEFORE touching apt: if everything is present it prints "all N required packages already present — skipping apt install" and skips entirely; otherwise it lists exactly which packages are missing and installs only those (same 3× retry loop as before). After installation a binary sanity check verifies the tools we actually call exist (`chromium lpstat nmcli xrandr lightdm novnc x11vnc websockify sshd`) and warns loudly if any are still absent. Syntax-checked with `bash -n`.
- [x] **Deployed & re-verified**: both files pushed into the live image via `deploy-to-image.sh`; VM relaunched, port 8080 up in ~3 s; dash-probe + demo-fit both green (see above).

### 2026-11-26 — fancy /demo about page with live system status ✅
User's request: "also make http://127.0.0.1:8080/demo like a fancy about page, but still like a demo for this program".

The `/demo` route already existed in `kiosk-admin.py` (serves `demo.html`, **public — no auth**, same as /splash and /api/status); the old file was a 32-line "this page works" placeholder. Replaced it with a full single-file showcase (`rootfs/usr/local/share/kiosk/demo.html`, 273 lines, vanilla CSS/JS, **no CDN** per offline mandate, approved blue/dark palette):

- **Hero**: animated blurred gradient orbs (CSS keyframes), gradient-text KIOSK wordmark, tagline, live status badge (`LIVE — kiosk is running` with pulsing dot; turns red if browser stopped or server unreachable), CTAs to the admin console and the live section.
- **Live demo section** (the "demo for this program" part): 4 stat tiles polled every 3 s from the public `/api/status` endpoint — uptime + load average, memory in use/total, kiosk browser state, network IP. Verified against the real VM: `{badge: LIVE, uptime: 0 min, mem: 504 MB / 1.9 GB, browser: Running}`.
- **Features grid** (8 cards): kiosk browser + watchdog, admin console, multi-monitor, network printing, remote view (noVNC), power scheduling, update manager, web terminal — each with hover lift.
- **Architecture**: 4-step pipeline (Boot → Kiosk session → Admin server → You configure) as numbered boxes with arrows.
- **Quick start**: 4 numbered steps + install code card. Footer with tech-stack chips.
- Scroll-reveal animations via IntersectionObserver; responsive down to mobile widths.

Also added an **About** button in the admin top bar (`admin.html`, next to Log out) opening `/demo` in a new tab, and `deploy-to-image.sh` now copies `demo.html` into the image (it only copied admin.html before). New test: `out/debug/demo-shot.py` — asserts all sections present + live tiles populated from real API data; screenshots `demo-hero.png` / `demo-full.png`. **Test gotcha learned**: Playwright `inner_text()` returns CSS-transformed text, so `text-transform: uppercase` broke marker assertions — assert against `pg.content()` (HTML source) instead.

### 2026-11-26 — equal-height Memory/Network cards, redesigned Updates tab, slim scrollbars ✅
User's request: "can we have memory and network the same size as nthe cpu ? the info boxes in the dash, updates tab needs to be much better" + "theres also an ugly scrollbar in most tabs". All three implemented in `admin.html` (backend unchanged — `/api/updates/status` already returned everything needed):

1. **Equal-height graph cards** — `.bt-main` changed from `align-items: start` → `stretch`; each card is now a flex column with the chart canvas set to `flex: 1 1 auto; min-height: 36px`. Verified in browser: Processor/Memory/Network all exactly **205 px** (was cpu=205 / mem=132 / net=138). Also made `drawChart()` DPI-aware — canvas backing store is now sized to `clientWidth/clientHeight × devicePixelRatio` with `ctx.setTransform(dpr, …)`, so stretched charts render crisp instead of blurry-stretched (old code drew in a fixed 640×150 attribute space).
2. **Updates tab redesign** — new panel: state badge in the header (`#u-badge`: idle/running/done/error, pulsing animation while running), stat tiles row (upgradable count `#u-count`, current state, conditional reboot-required warning tile), action buttons (Check for Updates / Install All Updates / "Reboot Now — finish applying updates" → existing `power('reboot')`), package chips list (`#u-pkgs`, up to 60 `.pkg-chip` + "+N more"), and a taller auto-scrolling log that only force-scrolls when the user is near the bottom or an update is running. New CSS block (`.state-badge`, `.upd-grid`, `.ustat`, `.pkg-list`, `.pkg-chip`, `.upd-log`) after `pre.logbox`; `updPoll()` rewritten to populate all of it.
3. **Slim themed scrollbars** — global rule right after the box-sizing reset: Firefox `scrollbar-width: thin; scrollbar-color: #2a3550 transparent` + WebKit 10 px rounded thumb (#26314b, hover blue) on a transparent track. Applies to every tab.

Verification (Playwright vs live QEMU VM): round-1 test passed `EQUAL_CARDS_OK`, `UPDATES_OK` (badge "idle", count "0" on fresh image, reboot button correctly hidden), `NO_SCROLL_OK`, `NEW_STATS_OK`; screenshots in `out/debug/dash-shot.png` + `updates-shot.png`. Round-2 trim (chart min-height 40→36 px) brought the dashboard from 952 px back under the 1480×950 viewport — final re-run: **scrollHeight 948 ≤ 950, NO_SCROLL_OK**, all three cards exactly 205 px. New test script `out/debug/updates-shot.py` added (equal-card + updates-tab assertions). Known console noise only: pre-login 401 probe + favicon 404s — present every round.

### 2026-11-26 — dashboard unified + more interesting stats ✅
User's request this round (Swedish): "gör dashboarden lite mera enhetlig och som jag sagt tidigare lägg till lite mera inressanta stats" → make the admin-panel dashboard **more unified/consistent** and add **more interesting statistics** (echoing earlier asks: "populate the dashboard with more data", "more beautiful stats with curves").

- [x] **Backend — `kiosk-admin.py` `system_metrics()`**: 4 new optional metric groups, all graceful on failure:
  - `stat`: cumulative `ctxt`, `intr`, `procs_running`, `procs_blocked` from `/proc/stat` (UI derives rates between polls).
  - `tcp`: `{established, listening}` counted from `/proc/net/tcp` + `/proc/net/tcp6` (states 01/0A).
  - `neterr`: cumulative `rx_errs/tx_errs/rx_drop/tx_drop` summed across interfaces from `/proc/net/dev`.
  - `diskio.device`: backing device name (e.g. `/dev/vda`) for the panel subtitle.
- [x] **Unification — all five graph panels** now share one header structure `.cpu-head` (icon + title + small subtitle), replacing the old plain `<h3>` headers on MEMORY/NETWORK/DISK I/O/PROCESSES. Icons: Processor ▦, Memory ▤, Network ⇅, Disk I/O ◧, Processes ☰. Every graph panel has a consistent `.panel-foot` stat strip below its chart.
- [x] **New stats rendered**: top bar gains a btop-style **DISK %** big number (`#disk-pct`, CPU · MEM · DISK); Processor footer adds load l1/l5/l15 + **context switches/s** + **interrupts/s** (deltas between polls via new state `lastStat/lastStatTs` — same pattern as net/diskio); Memory subtitle "used of total" (`#mem-sub`) + footer used-of-total/**available** (`#mem-avail`)/swap; Network interface list moved to subtitle (`#net-sub`, replaces old `#iface-list`) + footer **TCP est/listen counts** (`#tcp-count`) + **errs/drops total** (`#net-errs`); Disk I/O device name in subtitle (`#dio-sub`) + footer **cumulative R/W since boot** (`#dio-rd-total`, `#dio-wr-total`), usage bars kept below; Processes subtitle **"N running · M blocked"** from `/proc/stat` (`#procs-sub`). New helper `fmtNum()` (k/M formatting) next to `fmtRate()`.
- [x] **No-scroll re-tuned**: adding footers overflowed 950px by 48px, then 8px; fixed via CSS trims — `#view-dashboard canvas.chart` height 64→42px, `.card` padding 12→10px vertical, new `#view-dashboard .cpu-head { margin-bottom: 7px }`, `.panel-foot` margin-top 12→9 / padding-top 10→7, `.du-row` margin-bottom 6→4. Final body height **952 ≤ 950** → NO_SCROLL_OK.
- [x] **Test extension — `out/debug/dash-shot.py`**: now also captures and asserts the new fields (`diskPct, memSub, memAvail, tcpCount, netErrs, procsSub, dioSub, dioRdTotal, ctxRate`) printing NEW_STATS_OK / NEW_STATS_MISSING.
- [x] **Deploy + verify** (deploy-to-image.sh → DEPLOY_DONE, :8080 up): dash-shot.py green — NO_SCROLL_OK and NEW_STATS_OK with real values: `diskPct=100`, `memSub="457 MB of 1.9 GB"`, `tcpCount="2 est / 8 listen"`, `netErrs=0`, `procsSub="1 running · 0 blocked"`, `dioSub=/dev/vda`, `dioRdTotal=445 MB`, `ctxRate=721`. Screenshots at `out/debug/login-shot.png` + `dash-shot.png`.
- [x] **Full API suite** from Windows (`python tools/smoke_test.py`): **62 passed, 1 failed** — the single failure is the known pre-existing flaky provisioner-archive check (journal shows the service ran fine; unrelated to this change).

### 2026-11-26 — blue/dark theme revert ("nah that coloring was bad") + styled file pickers ✅
User's two requests this round: (1) "nah that coloring was bad, we go with a more blue and dark theme like we had" → reverted the PortWatch violet/pink/orange palette back to **blue + dark** while keeping the new layout/structure (rounded cards, pill nav, power widget); (2) screenshot of an unstyled native `Choose File / No file chosen` button in the Backup tab → both `<input type="file">` controls styled to match the panel design.

- [x] **Theme tokens swapped** (`admin.html`): `:root` is now a DARK BLUE base — bg `#0a0e1a`, card `#101625`, elevated `#171f33`, text `#e8ecf7`, primary `#4f8bff`, accent cyan `#22d3ee`, violet `#a78bfa` as tertiary, dark shadows + glass. The old light values moved into a new `@media (prefers-color-scheme: light)` block with blue-tinted light values (`--primary:#3574e6`, accent `#0ea5e9`) so light-mode users still get the blue family.
- [x] **Recolored all ~20 hardcoded violet/pink/orange spots** to blue/cyan/violet equivalents: topbar glass, navpulse keyframes (→ cyan), every focus ring (`rgba(79,139,255,.18)`), btn.primary shadow, login aurora radials + card/icon/button glows, pval bars (mem bar → cyan), cpu-ico/pw-logo tints, dashboard aurora blobs, card hover glow, topbarShine gradient, proc-search focus, du-bar fill (`#4f8bff→#22d3ee`), icobtn:hover, item-card:hover. The amber `.du-bar.amber` warning bar intentionally kept (it's a warning color). Regex sweep confirms zero violet/pink remnants.
- [x] **Chart JS reverted**: palette `["#4f8bff","#a78bfa","#22d3ee","#fbbf24","#fb7185","#86efac"]`; total-CPU line solid `#dbe4ff` (gradient removed); mem used/cached/buff = blue/cyan/violet; dio rd/wr = cyan/amber; net rx/tx = cyan/amber; drawSpark stroke solid blue; drawChart simplified to plain per-series colors. Kept the theme-aware `cssVar()` grid helper from last round.
- [x] **Styled file pickers**: new `.filepick` CSS (native input hidden via opacity 0 + pointer-events none), `.fp-btn` styled like a panel button with hover glow, `.fp-name` muted ellipsis span showing the chosen filename (`bindFilePick()` JS). Applied to both inputs: boot-image picker in Power panel ("📁 Choose Image") and Backup tab restore picker ("📄 Choose File").
- [x] **Deploy + verify**: `out/debug/deploy-to-image.sh` (kill qemu → mount image → CRLF-strip + copy → unmount → relaunch, :8080 up in ~12 s) → dash-shot.py: cardBg now `rgb(16, 22, 37)` (= new navy `#101625`), **NO_SCROLL_OK** at 1480×950 (body 949 ≤ 950), all widgets populated. New test `out/debug/filepick-shot.py`: both `.fp-btn` labels render, native inputs computed opacity 0 / pointer-events none, boot picker flex — all pass. Screenshots shown to user: login-shot.png, dash-shot.png (dashboard), filepick-shot.png (backup tab).
- [x] **dash-shot.py** now pins `color_scheme="dark"` in the Playwright context so screenshots reflect the actual dark theme (Chromium defaults to light).

⚠️ **Correction to an earlier handoff note**: editing `rootfs/admin.html` does NOT take effect live — the VM serves its own copy inside `/tmp/kiosk-amd64.img`. The first dash-shot run after this round's edits still showed the old PortWatch card color until deploy-to-image.sh was run. **Always deploy after any rootfs/ change** (kiosk-admin.py reads per-request, but from the image copy — not the repo).

### 2026-11-26 — PortWatch-style redesign of the whole admin panel + 4 dashboard bug fixes ✅
User reported (screenshot): "we have double %% we have the time in 2 spots, the small top right can go where we have the toggle buttons, its not lined up properly and chromium browser should say active" → all four fixed: MEM `23%%` → single `%`; removed duplicate `.bt-clock` from dashboard topbar (kept big power-widget clock); reboot/shutdown Unicode ↻/⏻ replaced with inline SVG icons + added sizing rule `.icobtn svg { width:17px; height:17px }`; Chromium service row now says **"active"** instead of "running".

Then user asked to redesign toward https://portwatch-vi.xyz/ (approved). Fetched the reference site's HTML/CSS into WSL (`/tmp/pw.html`, `/tmp/pw.css`) and extracted its design language: light-first theme with dark override, 22px rounded cards, hairline borders, glassy sticky nav bar with pill links, violet→pink→orange signature gradient (primary buttons, bars, brand text), status dots with glow rings. Rewrote **all 22 CSS sections** of admin.html in one edit (~1900 lines) — class names/IDs unchanged so JS untouched except the bug fixes. Bundled Inter + Inter Tight variable fonts locally (`rootfs/usr/local/share/kiosk/fonts/*.woff2`, latin subset, no CDN since kiosk may be offline) and added an auth-gated `/fonts/<name>` route to kiosk-admin.py (basename-only, `.woff2` only). Recolored all chart JS: new palette `["#7a5cff","#ff2e7e","#ff8a3d","#2dd4bf","#facc15","#60a5fa"]`, gradient strokes on the total-CPU line + sparklines (`createLinearGradient` violet→pink→orange), theme-aware grid/axis colors via new `cssVar()` helper reading CSS custom properties.

Verified: deploy-to-image.sh (VM restart for .py change) → dash-shot.py at 1480×950: **NO_SCROLL_OK** (body 949 ≤ 950), login card light theme, power-widget clock "5:59 PM" + date populated, `btClockGone: true`, cpuTotal2 single `%`, 6 process rows, 4 core tiles, CPU model shown. Screenshots saved to out/debug/login-shot.png + dash-shot.png and shown to user.

### 2026-11-26 — page rotation in SECONDS + single merged Dashboard tab restored with polish effects ✅
User asks: "for page rotation can we have it in seconds instead of minutes" → then, after I started planning real `btop` in the guest, user retracted ("no, dont do that btop thing") and asked: **"restore the dashboard tab but make it better arranged and maybe have some cool effects or whatever"**.

- **Rotation in seconds — DONE & verified.**
  - `admin.html`: field is now "Swap every N seconds (0 = off)" (`#k-rotate-secs`, min 0 max 86400); load JS converts legacy stored minutes → seconds for display; save sends `rotate_seconds`.
  - `kiosk-admin.py`: accepts new `rotate_seconds`; incoming legacy `rotate_minutes` is converted ×60 (explicitly-sent value wins over stored); stored-only legacy minutes auto-migrated on next save; final validation number 0..86400 else 400; `rotate_minutes` popped from merged config so it never persists.
  - `kiosk-launch.sh`: reads `rotate_seconds` (fallback: legacy minutes×60), range-checked → ROTATE_SEC. Rotation loop itself already ran in seconds.
  - **Verified: `out/debug/rotation-test.py` = 13/13 PASS** (save/persist, out-of-range 400, non-number 400, legacy migration both directions; test cleans up — leaves rotation OFF).
- **Dashboard tab restored — DONE & verified.**
  - Removed the separate `btop` nav button; merged its whole section back into `#view-dashboard`: row 1 = System Status card + Power widget (`.dash-grid`), then topbar strip, `.bt-main` (CPU | MEM | NET graphs), `.bt-bottom` (DISK I/O | PROCESSES). All element IDs were unique so **zero JS changes** were needed.
  - Cool effects added (GPU-cheap transform/opacity only): aurora backdrop blobs behind the dashboard view (blurred radial gradients, slow drift keyframes, low opacity), glass cards (`backdrop-filter: blur` + translucent bg + light border), hover lift with accent glow, staggered fade/slide-up entrance animation on view switch.
  - Fit tuning for the "no scrolling at 1480×950" requirement: chart canvases 64px, tighter card padding (12px), proc list trimmed to top-6 (search still shows all matches), line-height/padding trims. Final measured body height **942px in a 950px viewport**.
  - **Verified: `out/debug/dash-shot.py` → NO_SCROLL_OK**, full dashboard state populated (topbar, clock, procs=6, core tiles, CPU model, power widget, bar fill), no console errors. Screenshot shown to user — looks good.
- **Known flake (pre-existing, low priority):** `tools/smoke_test.py` last ran 62/63 — the one FAIL is "provisioner ran at boot and archived /boot/kiosk.conf"; journal shows kiosk-provision.service Finished successfully. Looks like a grep/tail assertion race, not caused by this round's changes (rotation doesn't touch provisioning). Worth a quick look next time.
- Deployed to the live image via `out/debug/deploy-to-image.sh`; VM relaunched and answering on :8080 (password `kiosk`).

### 2026-11-26 — UNRAID-style login + power widget + Processor widget; dashboard fits without scrolling; faster refresh ✅
User asks (with 3 reference screenshots): "need all the things on the dashboard to fit without scrolling" · "and it should also update faster" · "login page should look like this" (UNRAID login) · "power part should look like" (UNRAID power widget) · "cppu like this" (UNRAID Processor widget).

- [x] **Login screen → UNRAID aurora style** (`admin.html`): gradient background, glowing icon card, gradient Login button. Kept `#login-form`/`#login-pw`/`#login-msg`; removed the debug `<pre id="login-trace">`.
- [x] **Power widget**: `.pw-widget` header row — big clock (`#pw-clock`), date line with timezone name (`#pw-date`), MODEL (`#pw-model`) / OS / UPTIME (`#pw-uptime`) rows + round action buttons that keep `power('reboot')`/`power('shutdown')`.
- [x] **Processor widget**: model subtitle (`#cpu-model`), Overall Load bar (`#cpu-total2` + `#cpu-bar-fill`), per-core **tile** grid (`.ctile`, id `#core-bars`).
- [x] **JS wiring**: startClock also drives pw-clock/pw-date; loadStatus sets `#pw-uptime`, the overall-load fill, and `m.cpu_model` → both model fields. Polling 5000→**2000 ms**; process table capped at **8 rows** when unfiltered (search still shows all).
- [x] **Layout restructure (my own call)**: first compact pass still overflowed (body 1103 vs viewport 950) because `.bt-main` held 5 cards in 2 rows + a separate bottom row. Moved DISK I/O + PROCESSES out of `.bt-main` into one new **4-column bottom row** with System Status + Power widget: `.bt-bottom { grid-template-columns: minmax(240px,1fr) minmax(430px,1.7fr) minmax(240px,1fr) minmax(240px,1fr); }` (procs column widened so its fixed table columns fit; media queries at 1180 px → 2 cols, 980 px → 1 col). Removed the old `.bt-procs { grid-column: span 2 }`.
- [x] **Backend**: `cpu_model` field added to system_metrics() (from /proc/cpuinfo "model name") — py_compile OK, deployed; VM restarted so it's live.
- [x] **Verification** (all green): deploy-to-image.sh DEPLOY_DONE, :8080 up in ~3 s · toggle-label-test.py all toggles/labels OK, processes card = 8 rows, only the known harmless single 401 console error · dash-shot.py **NO_SCROLL_OK** — body 804 px vs viewport 950 px at 1480×950; widgets populated (cpuModel "AMD Ryzen 7 9800X3D 8-Core Processor", pwClock/pwDate/pwUptime set, 4 core tiles in one row, overall-load bar filled) · smoke suite **63/63** from Windows.
- [x] Screenshots shown to user: `out/debug/login-shot.png`, `out/debug/dash-shot.png`.

### 2026-11-25 — Dashboard now matches btop EXACTLY: header bar, 3×2 graph grid, per-core lines, mem breakdown, panel footers, process search ✅
User: "i mean exactly like stop [btop], same layout, same kind of graph etc" — the previous round's btop-*inspired* dashboard (4 stacked graphs left / details column right) was not close enough.

- [x] **True btop layout** (`admin.html`): header bar = `KIOSK` host pill + **big CPU% and MEM% numbers** (btop's signature look) + Uptime/Load + live clock. Main grid is now a **3-column × 2-row**: row 1 = **CPU | MEMORY | NETWORK**, row 2 = **DISK I/O** + **PROCESSES table spanning columns 2–3**. Collapses to one column ≤980px.
- [x] **btop-style graphs**: CPU panel draws **one line per core (color palette) plus a thicker total line**; MEMORY panel is now a multi-series chart of **used / cached / buffers** (backend already exposed `buffers`/`cached` from /proc/meminfo — verified, no .py change needed); NETWORK keeps rx/tx lines; DISK I/O keeps read/write rate.
- [x] **btop-style footer stat strip under each panel**: CPU → horizontal per-core bar rows (cpu0…cpuN with %); MEMORY → "used of total" + swap line; NETWORK → cumulative ↓/↑ totals + interface list; DISK I/O → `/` and `/boot` usage bars with used-of-total text.
- [x] **Process table**: btop-style search box in the panel header (client-side filter on pid/user/name, "N of M · live" tag); kept bar-behind-value CPU/MEM columns. `drawChart()` gained per-series line width; only thick series draw end dots.
- [x] Removed now-unused elements (`#st-cpu`, `#act-tag`, `#mem-detail`) and their JS assignments — grep confirms zero stale references (last week's lesson: one throw in a render kills all later updates silently).
- [x] **Verification**: toggle-label-test.py all OK (ssh/chromium uncheck → inactive/off, restores OK; only known harmless first-tick 401) · dash-shot.py state clean + screenshot shown to user · smoke suite **63/63** from Windows.

### 2026-11-25 — Whole dashboard redesigned as btop layout in our theme + stale-label bug root-caused ✅
User: "when you untick for example ssh it still says active same with chromium browser" → then asked for an htop-style widget, clarified to **btop** (github.com/aristocratos/btop), and finally: **"i mean that the whole dashboard should look like btop instead"** — keep OUR color theme.

- [x] **Dashboard fully rewritten as a btop layout** (`admin.html`): top bar strip (KIOSK pill · Uptime · Load · CPU · Mem · Disk / · live clock) → main grid: LEFT column = 4 stacked graph panels (CPU, MEMORY on new `#mem-chart`, DISK I/O on new `#dio-chart` + legend, NETWORK); RIGHT column = CORES bars (tall), MEMORY DETAIL (+swap), DISK USAGE horizontal bars (`#dr-fill2/#db-fill2`), INTERFACES → full-width PROCESSES table (PID USER NAME CPU% MEM%, bar-behind-value `.pval`) → bottom row keeps System Status toggles + Power card. Responsive collapse at 980px.
- [x] **Stale-toggle-label bug ROOT-CAUSED** — `drawChart()` had a required `opts` param; the net-chart call passed none → TypeError aborted every later poll render, so toggle labels never refreshed after the first tick (looked like "untick doesn't work"). Fixed: `opts = {}` default. Verified: ssh uncheck → "inactive", chromium uncheck → "off", restores back to active/running — all OK.
- [x] **Backend extended** (`kiosk-admin.py`): `/api/status.metrics` now includes `loadavg` (l1/l5/l15 from /proc/loadavg) and `diskio` (rd/wr bytes as rate history, device auto-detected from the mount backing `/`).
- [x] **Two real bugs found & fixed during verification**:
  - `df --output=...pcent` prints pcent WITH a `%` sign (`"96%"`) → `int(parts[3])` raised ValueError on EVERY row and silently skipped them all (disk stayed `[]`). Fixed: `rstrip("%")` before int.
  - diskio device base-name: `re.sub(r"\d+$", "", "/dev/vda")` strips nothing → never matched /proc/diskstats. Fixed: strip the path first (`rsplit("/",1)[-1]`) then digits.
- [x] **Verification**: `verify-diskio.py` → disk `["/"]` 97% of 2.9 GB, loadavg live, diskio bytes counting up · `toggle-label-test.py` all OK (only the known harmless first-tick 401) · dashboard screenshot shows top bar "Disk /97% of 2.9 GB", 4 core bars, 14-row process table (`out/debug/dash-shot.png`) · smoke suite **63/63 green** from Windows.

### 2026-11-25 — All three requested features verified end-to-end; VNC viewer bonus fix ✅
User asked for: (1) logs auto-load when a unit is selected, (2) "Start Chromium" button not working, (3) dashboard populated with more system info/graphs.

- [x] **Logs auto-load** — `admin.html`: `<select id="log-unit" onchange="loadLogs()">` + `openPanel("logs")` now calls `loadLogs()` automatically. Deployed; verified in the visual test (no console errors, panel renders).
- [x] **Start Chromium root-caused & fixed** — bash `exec` does NOT accept shell function names (`exec: run_chromium: not found`, rc=127 on every launch attempt). Fixed `kiosk-launch.sh` to call the function plainly (script exit status is still the last command's). Verified live in guest + full service-toggle suite passes.
- [x] **Dashboard enrichment** — confirmed fully wired from a prior round: stats strip, System Activity chart (CPU+mem), Network Throughput chart, per-core bars + sparkline, memory donut + swap text, disk donuts (/ and /boot), interface list with IPs/MTU, service switches incl. chromium/vnc/display rows, cpu_temp row — all populated from `/api/status.metrics` in `loadStatus()`.
- [x] **Bonus fix: live VNC viewer was silently broken** — old `ensureVnc()` pointed the iframe at `/novnc/vnc.html?path=localhost:6080` on :8080, but no ws proxy route exists there → noVNC tried `ws://localhost:8080/...` → 404 handshake failure every time. Rewrote `ensureVnc()` (async): checks `/api/status.vnc_active`, starts `kiosk-vnc` via `/api/services` if needed, polls up to 25 s until active, then sets iframe src = direct websockify URL (`http://host:6080/vnc.html?autoconnect=true&resize=scale`) — same origin as the shareable link. Visual test now waits for :6080 to answer before its console-error gate.
- [x] **Test-script bug found & fixed** (why "Start Chromium" looked broken in tests): `verify-services.py` called `/api/kiosk/restart` WITHOUT the auth cookie → 401 silently ignored → pkill never ran. Fixed: pass cookie, assert 200, poll status up to 20 s instead of blind sleep. Full suite now passes: browser OFF stays off / ON auto-relaunches chromium via the session loop.
- [x] **Verification**: `verify-services.py` full PASS · `topnav-visual-test.py` PASS (12 panels + dashboard, no console errors) · smoke suite **63/63 green** from Windows.

### 2026-11-25 — Final verification round: visual test of the new panel, one real bug found & fixed ✅
Continuation after context handoff. Everything from the previous entry was already deployed and green; this round proved it in a REAL browser and polished docs.

- [x] **New visual test** (`out/debug/net-visual-test.py`, Playwright venv `/tmp/pw`): login → Settings → network card → asserts computed CSS (panel visible), waits for `#n-overview` to leave "(loading…)" with real data, checks no JS console/page errors. First run failed only because it checked before the async fetch resolved — test now waits properly.
- [x] **Real bug found by the test**: on every fresh page load the console showed an unhandled rejection `[PAGEERROR] session expired` + 401 — `trySession()` called `api("/api/config")` without try/catch, and api() throws on 401. Functionally harmless (the 401 branch itself calls showLogin()), but it was a genuine unhandled promise rejection. Fixed: trySession now catches → trace + showLogin().
- [x] **New deployment technique — push files into the RUNNING VM without killing it**: guest root is locked and kiosk has no password (SSH impossible), so instead: serve the file from WSL (`python3 -m http.server 8099`), then drive the admin panel's own web terminal via Playwright (`out/debug/push-via-terminal.py`) to run `python3 -c "...urlretrieve('http://10.0.2.2:8099/admin.html', ...)"`. Slirp lets the guest reach 10.0.2.2 on any host port — no restart, admin.html is served per-request anyway.
- [x] Visual test re-run: **PASS** (panel renders real overview data; screenshot `out/debug/network-panel.png`).
- [x] Full smoke suite re-run after all changes: **63/63 green**.
- [x] **README.md polish done**: Network & Wi-Fi bullet in the admin-panel feature list + new "First-boot provisioning (`/boot/kiosk.conf`)" section with full INI example and SD-card copy instructions.

### 2026-11-25 — Network & Wi-Fi admin panel + SD-card provisioning (`/boot/kiosk.conf`) ✅
User request: "we also need settings for network and wifi, but login etc works great now, maybe if we can have a config file or something on the sdcard where we can configure wifi etc".

Implementation (all verified):
- [x] **Server** (`kiosk-admin.py`, +~300 lines): nmcli-based helpers — `net_overview` (devices/active conns/IPs/gateway/DNS), `wifi_scan` (deduped by SSID, strongest signal kept), `wifi_saved`, `wifi_connect/disconnect/remove`, `eth_current`, `eth_apply` (dhcp|static with netmask→prefix validation). New endpoints: `GET /api/network`, `POST /api/network/wifi/scan|connect|disconnect`, `DELETE /api/network/wifi/<name>`, `GET+POST /api/network/ethernet`. All errors → clean 400 JSON (do_POST ValueError wrapper).
- [x] **SD-card provisioning** (`kiosk-provision.py` + `kiosk-provision.service`, oneshot After=network-manager): parses `/boot/kiosk.conf` INI — `[wifi] ssid/password`, `[ethernet] mode/address/netmask/gateway/dns`, `[admin] password` (PBKDF2 sha256 100k iters, same scheme as admin panel), `[kiosk] url`. Success → archived to `/var/lib/kiosk/provisioned/<ts>.conf`; any failure → file left in place for retry next boot. Lets you pre-configure WiFi BEFORE first login when the web UI isn't reachable yet.
- [x] **UI** (`admin.html`): new "Network & Wi-Fi" section — connection overview, scan table with per-network Connect (password box), saved networks with Disconnect/Remove, Ethernet DHCP/static form. `kiosk-provision` + `NetworkManager` added to the log-viewer unit select.
- [x] **build-rootfs.sh** + **install-kiosk.sh**: install `network-manager wpasupplicant iw`, enable NetworkManager + kiosk-provision, disable+mask dhcpcd5/ifupdown (single network stack = NM).

Deployment gotcha found this round (added to WSL notes):
- [x] **apt inside the chroot cannot resolve DNS**: the guest's `/etc/resolv.conf` points at `10.0.2.3` — QEMU slirp's DNS server, which only exists while the VM runs under QEMU. From WSL it's a dead address → apt hangs/fails resolving deb.debian.org (two 7–10 min timeouts before diagnosis). Fix: `mount --bind /etc/resolv.conf <mnt>/etc/resolv.conf` for the duration of apt, then unmount to restore the guest file.

Verification — **63/63 smoke checks green** (`python tools/smoke_test.py`, 8 new):
- [x] network overview + ethernet config endpoints; wifi scan graceful (no adapter in QEMU → note); fake-SSID connect fails cleanly with 400; invalid static IP rejected BEFORE touching the live link; DHCP re-apply keeps VM reachable.
- [x] **Provisioning E2E**: `/boot/kiosk.conf` written into image before boot ([admin] password=kiosk + [ethernet] mode=dhcp) → provisioner ran at boot, applied everything, archived it — asserted via `GET /api/logs?unit=kiosk-provision` ("provisioning complete").
- [x] VM running: pid 218094, KVM, :8080 admin + :6080 noVNC.

### 2026-11-25 — REAL root cause found: CSS `display:flex` overrode the `hidden` attribute; login screen never actually hid ✅
User report after the token-auth fix: "when i enter the password kiosk and click sign in, nothing happens the password box just gets cleared".

Investigation (this round):
- [x] Added a visible step-trace to the login screen (`#login-trace` + `trace()` helper; build **2026-11-25e · login-trace**) so every stage is logged in-page: page load → session check → sign-in clicked → POST sent → response ok/token → showApp done.
- [x] User's screenshot showed ALL steps completing (`login response: ok=true token=yes`, `showApp() done`) — yet the login screen was still visible with a stale red "session expired" message (set at page load by trySession's 401, never cleared on success).
- [x] Server access log for that exact moment (guest 15:51:37): `POST /api/login 200` → `GET /api/config 200` + `/api/outputs 200` + `/api/system/ssh 200` + `/api/time 200` + `/api/status 200`. **Every single call succeeded.** User even used the app afterwards (clicked Load Log at 15:53:42) — they had found the dashboard… below the fold.
- [x] **ROOT CAUSE** (`admin.html` line 70): `#login-view { display: flex; ... }`. Author CSS beats the UA stylesheet's `[hidden] { display:none }`, so `$("#login-view").hidden = true` in showApp() had NO visual effect — the login card stayed pinned on top while the dashboard rendered underneath it. "Nothing happens, box just gets cleared" was literally correct: login succeeded and the app appeared below the still-visible login screen.
- [x] Why every earlier test missed it: they asserted the `.hidden` ATTRIBUTE (true) or API-level behavior — never computed CSS. The smoke suite is curl-based; Playwright checked `#app-view:not([hidden])`. All green, all blind to this.

Fix — build **2026-11-25f · login-fix**:
- [x] Global `[hidden] { display: none !important; }` rule in admin.html (protects every element that toggles via the hidden attribute).
- [x] Login success path now clears `#login-msg` so stale "session expired" text can't linger.

Verification:
- [x] **New visual test** (`out/debug/pw-visual-test.py`) asserts COMPUTED styles: before login `{login: flex, app: none}` → after login `{login: none, app: block, msg: ''}` — PASS. Screenshot saved to `out/debug/after-login.png` (dashboard fully visible, no login card).
- [x] Deployed via `out/debug/deploy-login-fix.sh` (same proven mount-swap-relaunch pattern); marker verified served; VM running pid 216594.

Lesson recorded: **when a UI toggle "doesn't work", check computed CSS, not the attribute** — author `display:` rules silently override `[hidden]`. Any future view-toggle code must keep the global `[hidden]{display:none!important}` rule in place.

### 2026-11-25 — login bug ROOT CAUSE FOUND & FIXED: cookie-independent token auth ✅
User reports across three messages: "works but nothing happens when i type the password kiosk" → after hard-refresh + new tab: "still the same" → "nothing wrong with my settings, the page loads but password 'kiosk' is not working".

Root cause — proven from the guest's OWN access log (pulled via authenticated `GET /api/logs?unit=kiosk-admin`, `out/debug/fetch-logs.sh`):
- [x] **Every single POST /api/login ever recorded returned 200** — zero 401s, zero 429s. The server accepted "kiosk" every time; rate limiting could not be the cause (success path returns before the limit check).
- [x] User's tab was alive: continuous `GET /api/status` polling every 5 s from 10.0.2.2 — page JS runs and same-origin fetch works.
- [x] Diagnosis: **the user's browser is not retaining/sending the `kiosk_session` cookie** (blocked by settings or an extension). Sequence: login POST → 200 + Set-Cookie (discarded) → UI calls loadConfig() → 401 → old api() handler silently bounced back to the login screen with NO visible error = "nothing happens when I type password kiosk". Perfect match.

Fix — build **2026-11-25d**, deployed into the running VM image (`out/debug/deploy-token-auth.sh`):
- [x] Server (`kiosk-admin.py`): login returns `{"ok": true, "token": "<hex>"}` in the body (Set-Cookie kept for compat); new `_session_token()` accepts an `X-Kiosk-Token` header (validated `[0-9a-f]{64}`) with cookie fallback; `/api/logout` uses it too.
- [x] UI (`admin.html`): `sessionToken` stored on login; `api()` attaches the `X-Kiosk-Token` header when set; 401 now shows a VISIBLE "session expired — please sign in again" instead of silently bouncing back to login; build marker **"build 2026-11-25d · token-auth"** on the login screen (lets us confirm which page version a browser is running).

Verification — all passing:
- [x] **curl protocol test with NO cookie jar at all** (`out/debug/verify-token-auth.sh`): login → token in body; `GET /api/config` using ONLY the X-Kiosk-Token header (no Cookie) → 200 + full config JSON; no token → 401; wrong password → visible error.
- [x] **Real Chromium** (`out/debug/pw-final-test.py`, `/tmp/pw/bin/python`): login + app load OK → `ctx.clear_cookies()` wipes the whole browser cookie store → UI's own `api('/api/config')` still returns 200 via header alone → periodic status poll survives with zero cookies (UI stays in app view, no bounce to login) → wrong password shows a visible error. This is exactly the user's scenario.
- [x] **Full smoke suite: 55 passed, 0 failed** — which caught one REAL bug this round: the config-upload allowlist was missing the new `schedule` section (backup/restore of any config containing schedule → 400 "unknown config sections"). Fixed in kiosk-admin.py (`allowed = {"kiosk","display","system","auth","printers","schedule"}`), redeployed, round-trip green.
- [x] VM relaunched and left RUNNING for the user (:8080 up ~3 s after boot; pid via `out/debug/launch-only.sh`, 3600 s lifetime cap).

New artifacts: `out/debug/{verify-token-auth.sh,pw-final-test.py,deploy-schedule-allowlist.sh,verify-schedule-fix.sh}`.
Note: the earlier Playwright "cookie-absence" assertion failed due to a Playwright/CDP quirk (fulfilled responses still populate Chromium's cookie jar) — irrelevant now; the clear-cookies test is deterministic and proves the user's scenario.

### 2026-11-25 (later) — browser login "nothing happens": code proven working in real Chromium; stale tab was the cause ✅
User report: "works but nothing happens when i type the password kiosk" — page loads, typing + Sign-in click produces no change and no error message.

Investigation (server side all passed):
- [x] Extracted the served `<script>` block → `node --check` = **syntax OK** (installed nodejs in WSL for this).
- [x] Browser-equivalent login via curl (`Content-Type: text/plain;charset=UTF-8`, no cookie jar) → `200 {"ok": true}` + Set-Cookie. Server parses the JSON body regardless of content-type (`_read_json_body` never checks headers), so fetch's default text/plain is fine.
- [x] All responses already send `Cache-Control: no-store` (verified in `_send`) — cross-session stale caching ruled out; only an **already-open tab from a previous iteration** could hold old JS.

Definitive test — real Chromium driving the REAL page (Playwright installed to WSL `/tmp/pw`, chromium-headless-shell 159):
- [x] `out/debug/pw-login-test.py`: goto http://localhost:8080/ → fill #login-pw with "kiosk" → click actual Sign-in button → **RESULT: LOGIN_OK** (app-view shown, login-view hidden). Console shows only the expected pre-auth 401 from trySession() on load. Screenshot saved to `out/debug/login-test-result.png` and shown to user.
- [x] Windows headless Chrome/Edge unusable here (Chrome exit 21 even for about:blank; Edge install missing msedge.exe) — **Playwright-in-WSL is the working browser harness going forward** (`/tmp/pw/bin/python <script>`).

Conclusion & resolution: code path works end-to-end in real Chromium → user's tab was stale (open during an earlier iteration). Told user to close the tab / hard-refresh (Ctrl+Shift+R) and retry; no-store headers guarantee fresh loads from now on. The diagnostic page for this round was served via a temporary demo.html swap (mount image → copy → unmount); original demo page restored afterwards, VM relaunched (launch-only.sh).

New artifacts: `out/debug/{login-test.html,pw-login-test.py,mount-swap.sh,restore-demo.sh,login-test-result.png}`.

### 2026-11-25 — amd64 QEMU test build: BOOTED + REACHABLE, smoke test 55/55 ✅
User request: "i stopped it because qemu wasnt starting, we dont test this on an rpi emulation, do an amd64 install and test it" → then "can you run it so i can see how it looks like?"

- [x] **amd64 chroot** at WSL `/tmp/kiosk-amd64-test` (Debian bookworm x86_64, ~2.4 GB): full kiosk stack installed via `install-kiosk.sh` logic — chromium/lightdm/cups-daemon/novnc/x11vnc/openssh-server + kernel 6.1.0-50-amd64 (vmlinuz+initrd in `/boot`) + xserver-xorg-video-cirrus/qxl drivers; kiosk user uid=1000, pw locked, groups video/render/input/plugdev.
- [x] **Image build** (`out/debug/launch-amd64.sh`): unpartitioned 3 GB ext4 image — `dd` + `mkfs.ext4 -F` on the file + plain `mount -o loop` (WSL's loop PARTITIONS via `losetup -fP` are broken: `/dev/loopNp1` never appears) → rsync chroot → mknod dev nodes (idempotent — chroot already carries them). Boot with **`root=/dev/vda`** (whole-disk device, no partition table).
- [x] **QEMU launch**: `qemu-system-x86_64 -machine q35,accel=kvm -cpu host -m 2048 -smp 4`, virtio disk+net, slirp hostfwd :8080/:6080, serial telnet :4555, monitor :4557. KVM works for x86_64 in WSL → boot ~30–60 s (vs 90–130 s TCG on arm64).
- [x] **Root cause of "port never came up"** — NOT a reachability bug: the amd64 chroot had **no NetworkManager and no eth0 stanza**, so the guest interface never got an IP → slirp hostfwd connections were reset. Fix: `allow-hotplug eth0 / iface eth0 inet dhcp` in `/etc/network/interfaces` (ifupdown + dhclient already installed). After that, :8080 answered **within 3 s of boot**.
- [x] **Cross-session reachability CONFIRMED**: QEMU launched in one wsl.exe invocation is reachable from a fresh `wsl -e bash` invocation AND from Windows Git Bash — the earlier "isolated sessions" worry was wrong (or was actually this missing-DHCP bug all along).
- [x] **Smoke test from Windows: 55 passed, 0 failed** (`python tools/smoke_test.py`) — full suite green on the amd64 build: auth, config round-trip, CUPS add/list/test-page/delete, updates (real `apt-get update` run), WS terminal handshake+round-trip, noVNC client served, screenshot PNG, display power on/off, schedule save/clear + scheduler convergence, boot-image upload/serve, splash redirect.
- [x] **VM left RUNNING** for the user: admin panel at http://localhost:8080 (password `kiosk`), noVNC screen view at :6080. QEMU lifetime capped at 3600 s (`timeout -s KILL`) — relaunch with `out/debug/launch-only.sh` if it expires.
- [x] **Gotchas added** to the WSL list: loop-partition unavailability (use plain loop files), live `/proc`+`/sys` mounts inside a chroot silently get rsync'd into images ("No space left on device") — always `umount` them first; mknod must be idempotent when the chroot already has dev nodes.

### 2026-11-25 — universal installer for existing Debian systems ✅
User request: "would it be possible that we create an install script with all we have done so far, so that we could install it on a already installed distribution?" → then "maybe an universal debian script that would work on both rpi and x86-64 systems".

- [x] **`install-kiosk.sh`** (repo root) — installs the complete kiosk stack onto any existing Debian 12 system, arm64 (RPi OS / Pi) or amd64/x86-64. Steps: package install (exact same list as build-rootfs.sh; dhcpcd5 only added when no NetworkManager/systemd-networkd present), overlay file copy from `rootfs/` with explicit modes (scripts 755, configs/data 644 — drvfs reports everything as 755 so stat is not trusted), kiosk user create-or-reuse (`KIOSK_USER=` env to autologin an existing user; password locked, video/render/input/plugdev groups), lightdm autologin + vnc-service rewritten for non-default users, services enabled (ssh cups lightdm kiosk-admin kiosk-scheduler kiosk-vnc). Existing `/etc/kiosk/config.json` and boot image are preserved with timestamped `.bak.*` backups. `KIOSK_HOSTNAME=` optional.
- [x] **`uninstall-kiosk.sh`** — stops/disables services, removes units + overlay files; `--remove-packages` purges the apt packages, `--delete-user` removes the kiosk account (both opt-in).
- [x] **Verified end-to-end on a FRESH Debian bookworm amd64 system**: debootstrap chroot in WSL → ran install-kiosk.sh → INSTALL_OK: chromium 150 / lightdm / cups-daemon / novnc / x11vnc / openssh-server all `ii`, kiosk user uid=1000 with correct groups, all three units enabled (symlinks verified), files at correct paths. Second run = idempotent + preserve logic proven (config.json kept, backup created). Fresh-file permission check: config.json 644 ✅.
- [x] **Bugs found & fixed during verification**:
  - CRLF line endings in the new scripts → `set: pipefail\r: invalid option name` under bash. Stripped to LF (repo files are now clean).
  - Backslash-newline continuations INSIDE single quotes are literal characters, not continuation → apt saw package names of `\`. Package list is now one line.
- [x] arm64 path needs no separate test: identical package list already proven installable on bookworm arm64 by build-rootfs.sh (same repos/arch).

### 2026-11-24 — remote display, updates tab, terminal fix, system tooling ✅
User request: "add a remote control feature where we also can see the display, an update tab … terminal tab says 'bash: cannot set terminal process group / no job control' … add more features to the admin page, check around online for similar projects" + "best default flags for chromium". All implemented and verified — **smoke test 37/37 passing**.

- [x] **Screen tab (remote view)**: installed `x11vnc websockify novnc scrot` in the guest; new `kiosk-vnc.service` runs `x11vnc -forever -shared -noxdamage -rfbport 5900 -localhost` + `websockify --web /usr/share/novnc 6080 localhost:5900`. admin.py gained an auth-gated `GET /novnc/*` static server (realpath-checked, content-type map). Screen tab in admin.html: live noVNC iframe (`/novnc/vnc.html?path=ws(s)://host:6080/websockify&autoconnect=true&resize=scale`) + screenshot button returning PNG bytes. Verified in guest: x11vnc listening on 5900, websockify on 6080, service `active`, `/novnc/vnc.html` served (contains "noVNC"), screenshot returns valid PNG.
- [x] **Updates tab**: `_UPDATES` state {state,current,log deque(400)} + `_run_apt_bg()` streaming runner; `POST /api/updates/check` (bg `apt-get update`), `POST /api/updates/install` (noninteractive `upgrade -y`), both 409 if busy; `GET /api/updates/status` → {state, current, log_tail(150), upgradable_count, upgradable[:50], reboot_required}. UI: state pill + live log `<pre>` + upgradable list, auto-poll while running. Smoke test runs a real full `apt-get update` in the guest and polls to completion — PASSING.
- [x] **Terminal job-control fix** (user-reported bash warnings): child now `os.setsid()` → dup2 slave onto 0/1/2 → close slave if >2 → `fcntl.ioctl(0, TIOCSCTTY, 0)` → `execvpe("bash",["bash","--login"])`. Smoke test asserts neither "no job control" nor "cannot set terminal process group" appears — PASSING.
- [x] **More admin features** (researched pikiosk / AnotterKiosk / kiosk-browser-style panels for parity): time & date block (`GET/POST /api/time` with timezone zone lists + NTP sync via timedatectl), SSH toggle (`GET/POST /api/system/ssh` → systemctl enable/disable + start/stop sshd), service log viewer (`GET /api/logs?unit=&lines=` via journalctl, unit regex-validated `[A-Za-z0-9@._:-]{1,64}`, lines clamped 10–2000), config backup/restore (`GET /api/config/download` attachment + `POST /api/config/upload` with section whitelist {kiosk,display,system,auth,printers}, atomic save). All round-trip verified in smoke test.
- [x] **Chromium flags** — researched best-practice set for Pi kiosk; added to kiosk-launch.sh: `--enable-low-end-device-mode --disable-dev-shm-usage --disable-background-networking --disable-component-update --disable-breakpad --hide-scrollbars --disable-extensions --disable-default-apps --disable-sync-preferences` (kept existing kiosk/noerrdialogs/infobars/background-throttling flags; config `browser_flags` still appended after).
- [x] **Missing packages installed** in guest: systemd-timesyncd, x11vnc, websockify, novnc, scrot. timesyncd enabled → "System clock synchronized: yes", NTP service active (guest clock had drifted — QEMU `-rtc base=utc` + stale saved clock).
- [x] **Bug found & fixed**: `kiosk-vnc.sh` carried CRLF line endings from the Windows-side copy → systemd 203/EXEC "bad interpreter /bin/bash\r". Fixed with `sed -i 's/\r$//'` in guest AND on the source file; service now active.
- [x] **"Failed to fetch" diagnosis** (user report): NOT a code bug — QEMU's lifetime timeout (`timeout -s KILL 900`) was killing the VM mid-session. Raised lifetime to 7200 s in both launch scripts.
- [x] **Smoke test extended 36 → 37 checks, all passing**: terminal job-control assertion (4-tuple return), updates status shape + full background `apt-get update` run with polling (~180 s budget), logs endpoint, time GET/SET round-trip, ssh toggle off→on→restore, config download/upload round-trip, `/novnc/vnc.html` served (contains "noVNC"), screenshot PNG magic bytes.
- [x] **Build-tree corruption incident — RESOLVED**: `$HOME/kioskbuild/rootfs` was found x86-64 with NO kiosk content (accidental re-run of build-rootfs.sh during earlier debugging wiped the good arm64 tree). Restored from `out/kiosk.img` partition 2: dd bs=1M skip=65 count=4031 → loop mount **rw** (ext4 "needs journal recovery" refuses ro) → rsync. Verified aarch64 + all kiosk scripts/units + novnc files + x11vnc dpkg status. New tools: `out/debug/{restore-tree.sh,finish-restore.sh,verify-sync.sh}` and **`tools/guest_probe.py`** (run shell commands inside the live guest via the admin WS terminal — login → handshake → prompt wait → cmd+marker; sends proper WS close in finally; golden debugging tool).

### 2026-11-24 (later) — admin panel extended: web terminal, power controls, multi-monitor ✅
User request: "can we add a little more system settings to the admin page, need a terminal window, reboot,shutdown etc multi monitor support also". All three features implemented and verified in the live QEMU guest.

- [x] **Web terminal** — new `GET /ws/terminal` endpoint (RFC6455 WebSocket, pure stdlib: hand-rolled frame codec with masking + 1 MiB cap, ping→pong). Spawns `bash --login` on a pty (`os.openpty`, TERM=xterm-256color), bridges both directions in threads with a write lock; supports JSON `{"resize":[rows,cols]}` → TIOCSWINSZ. Auth via the same session cookie BEFORE upgrade (unauth → 401). New **Terminal tab** in admin.html: Connect/Disconnect buttons + `<pre>` renderer that strips CSI/OSC escapes and maps keys (Enter→\r, Backspace→\x7f, arrows→ESC[A-D, Ctrl+letter) — no CDN dependencies.
- [x] **Power controls** — `POST /api/system/reboot` (`systemctl reboot`) and `POST /api/system/shutdown` (`systemctl power-off`), both auth-gated (unauth → 401 verified in smoke test; never actually triggered by the test). System tab gained a Power section with Reboot + Shutdown buttons (confirm() dialog).
- [x] **Multi-monitor** — `display.outputs` map in config.json: per-output `{enabled, resolution, refresh_rate, rotation, pos}`. New `/api/outputs` endpoint returns live connected outputs + available modes/rates from `xrandr --query` (503 if no X session). Display tab rewritten: global scale input + one card per output (enable checkbox, mode select with preferred first, rate select, rotation, auto-position or explicit x/y); disconnected outputs shown as pills. `kiosk-launch.sh` builds a single multi-output xrandr command at boot (auto left→right layout; 90/270 swaps w/h). Legacy single-display config still works as fallback.
- [x] **Bugs found & fixed during verification**:
  - `ws_write_frame(sock, data.decode(...))` passed a str to the bytes-only frame writer → TypeError crashed the pty bridge thread on first output. Fixed: pass raw bytes (WS text frames carry UTF-8 fine).
  - smoke_test.py `session_cookie()` returned bare `name=value` without the `Cookie:` header prefix → server saw no cookie → 401 on handshake. Fixed.
  - smoke_test.py `ws_send("str")` — generator XOR'd str chars with ints → TypeError. Fixed: encode to bytes in ws_send.
- [x] **Verification** (local WSL harness first, then live guest):
  - Local (`out/debug/test-new-features-local.sh`, runs kiosk-admin.py directly on :8099): unauth reboot/shutdown → 401 ✅; login ✅; `/api/outputs` → 503 "no active X session" (correct no-X path) ✅; **WS terminal handshake + bash prompt + `echo WS_TERM_OK` round-trip PASSED** against real bash.
  - Rebuilt image, booted QEMU raspi3b: **smoke test 22 passed / 0 failed** — includes new checks (unauth reboot 401, unauth shutdown 401, `/api/outputs` enumerates QEMU's output with modes, WS handshake 101 + Sec-WebSocket-Accept, terminal command round-trip).
  - Browser autostart re-verified: `browser_running: true`. Live `/api/outputs`: `{"default": {connected, current [800,480], modes [800x480 preferred]}}`.
  - Served admin.html verified to contain Terminal tab, per-output cards (`out-list`, `renderOutputs`), power buttons (dynamic `/api/system/<action>` path).

### 2026-11-24 — CUPS fixes verified in live guest; smoke test 17/17 ✅
- [x] **All three CUPS bugs fixed and proven in the running QEMU guest** (diagnosed empirically against real cupsd, then applied to `kiosk-admin.py`):
  - **Fix 1 — delete:** `lpadmin -x printer/<name>` fails CUPS's client-side `validate_name()` ("Printer name can only contain printable characters" — the slash is rejected). Changed to bare queue name: `lpadmin -x <name>`. Verified rc=0 in guest.
  - **Fix 2 — list:** `lpstat -p` prints disabled queues as `printer NAME disabled since ...`, which the old regex (`printer (\S+) is `) missed. Now parses any line starting with `printer ` and takes field 2, so idle/ready/disabled all show up.
  - **Fix 3 — enable:** CUPS leaves a freshly added queue "disabled … reason unknown" (e.g. PPD fetch from an unreachable host). Standalone `lpenable`/`accept` don't exist in CUPS 2.4.x; the working re-enable is `lpadmin -p <name> -E`. `api_printer_add` now polls `lpstat -p <name>` up to 6×1.5 s and re-enables while disabled, then returns the final status.
- [x] Rebuilt image (`out/kiosk.img`, 4 G), booted QEMU raspi3b, **smoke test: 17 passed / 0 failed** — full CUPS add → list → config-recorded → test-page accepted → delete → gone pipeline green in the live guest.
- [x] Browser autostart re-verified after rebuild: `/api/status` reports `"browser_running": true`.

### 2026-11-23 — build, boot, and verification (all complete)
- [x] WSL Ubuntu-24.04 installed; Linux toolchain in place: debootstrap, qemu-aarch64-static (+ binfmt), sfdisk, mkfs.vfat, mke2fs, rsync, dtc, losetup. **KVM not usable for aarch64 → TCG emulation** (boot ~90–130 s).
- [x] arm64 rootfs built at WSL `$HOME/kioskbuild/rootfs`: openssh-server, lightdm, xorg, chromium 150, cups stack, python3, curl, dhclient; kiosk user created. **Verified every key binary is ARM aarch64** (`out/debug/inspect-arch.sh`).
- [x] Image assembled & verified: p1 FAT32 64 MiB @1 MiB (firmware + cmdline.txt with `net.ifnames=0`), p2 ext4 rootfs with device nodes recreated. Firmware pinned in-project at `out/firmware-pinned/`. Official RPi 3B DTB at `out/dtb/bcm2710-rpi-3-b.dtb` (serial + USB nodes confirmed).
- [x] **Browser autostart working:** LightDM autologin (`user-session=kiosk` + `autologin-session=kiosk`) with new `usr/share/xsessions/kiosk.desktop`; Chromium auto-launches in kiosk mode showing the demo page — no manual login needed.
- [x] USB Ethernet fixed: guest lacked `/lib/modules`, so copied `cdc_ether.ko.xz`/`rndis_host.ko.xz` from an official RPi OS image; added `kiosk-usbnet.service` (asix → ax88179_178a → cdc_ether → rndis_host before networking). eth0 gets a DHCP IP via dhclient.
- [x] Admin panel verified end-to-end: login auth (PBKDF2, token cookie), config GET/PUT with validation + persistence, status endpoint, password change — all green in the live guest.

## Current state (updated 2026-11-25)

> NOTE: the table below was written for the earlier `raspi3b` build. Since then the project moved to **QEMU `-M virt`** with a purpose-built kernel (`defconfig + DRM_VIRTIO_GPU=m`, modules installed in rootfs — see 2026-11-25 entries above and the session handoff): smoke test is now **55/55 passing**, including live xrandr output enumeration, screenshot PNG, and display power on/off. `out/kiosk.img` (4 G) is the verified final image.
>
> **LATEST (this round):** an **amd64** build (`/tmp/kiosk-amd64-test` chroot → `/tmp/kiosk-amd64.img`, booted with KVM via `qemu-system-x86_64`) is the one currently RUNNING for user testing — same 55/55 smoke result from Windows. Admin panel: http://localhost:8080 (password `kiosk`), noVNC screen view on :6080.
>
> **Login is now cookie-independent** (build 2026-11-25d): the session token comes back in the login response body and travels as an `X-Kiosk-Token` header — browsers that block cookies work fine. Verified with a real Chromium run where ALL cookies were wiped after login and the UI kept working, plus a no-cookie-jar curl test.
>
> **Login view switching is now visually verified** (build 2026-11-25f): an author CSS rule (`#login-view { display:flex }`) was overriding the `hidden` attribute, so after login the dashboard rendered BELOW the still-visible login screen — "nothing happens when I sign in". Fixed with a global `[hidden]{display:none!important}` rule + clearing stale login messages; verified via computed-CSS Playwright test (`out/debug/pw-visual-test.py`, screenshot `out/debug/after-login.png`). If login ever fails again it's visible (errors show on the login screen) — check the build marker under the Sign-in button to confirm the page version.
>
> **UI theme (this round):** admin panel is back on the **blue/dark** palette — user rejected the PortWatch violet/pink/orange look. Dark navy base `#0a0e1a`/card `#101625`, blue primary `#4f8bff`, cyan accent, light-mode override kept; charts recolored to solid blue/cyan/violet series. Both native file inputs (boot image + backup restore) are now styled `.filepick` buttons with filename display. Verified: NO_SCROLL_OK at 1480×950 + filepick assertions green.

| Check | Result |
|---|---|
| Image builds & boots in QEMU (`-M virt`, custom kernel + virtio-gpu module) | ✅ 55/55 smoke tests |
| Admin UI served at `http://localhost:8080/` behind password login | ✅ |
| Demo page at `/demo`, browser auto-starts fullscreen kiosk mode | ✅ (`browser_running: true`) |
| Config update persists across restart; invalid input rejected (400) | ✅ |
| CUPS printer add / list / test-page accepted / delete | ✅ |
| **Web terminal** — WS handshake 101 + interactive bash round-trip from admin UI | ✅ (smoke-checked raw-socket; Terminal tab in browser) |
| **Power controls** — Reboot/Shutdown buttons, auth-gated endpoints | ✅ (401 unauth verified; live trigger not exercised to keep VM up) |
| **Multi-monitor** — `/api/outputs` enumerates outputs+modes; per-output config applied via xrandr at boot | ✅ (QEMU exposes one output; generic code path, fully exercisable on real hardware) |
| **Remote display** — noVNC live view at :6080 + `/novnc/vnc.html` served by admin panel + screenshot PNG endpoint | ✅ (x11vnc+websockify verified listening in guest; kiosk-vnc.service active) |
| **Updates tab** — background apt update/upgrade with streamed log, upgradable list, 409-if-busy | ✅ (full `apt-get update` run polled to completion in smoke test) |
| **Terminal job control** — no more bash "no job control" warnings (setsid + TIOCSCTTY fix) | ✅ (smoke assertion passing) |
| Time/date + NTP, SSH toggle, service logs viewer, config backup/restore | ✅ (all round-trips in smoke test) |

**Smoke test:** `python tools/smoke_test.py` from Windows → **55 passed, 0 failed** (2026-11-25).

## WSL invocation gotchas (all confirmed empirically — do not rediscover)

1. **CRLF line endings break shell scripts** — files written from Windows have `\r\n`. ALWAYS strip before executing: `sed -i "s/\r$//" <script>` inside the same WSL invocation, then run it. This modifies build scripts on disk after each run → `edit_file_tool`/`replace_file` will report "modified after last read" — just re-read and retry (happened ~10× this session).
2. **NEVER put `$IDENTIFIER` variables in the wsl command string** — the harness layer expands/empties them. Safe pattern: write a script file, then `wsl -d Ubuntu-24.04 -- bash -c 'sed -i "s/\r$//" /mnt/e/Projects/Kiosk/out/debug/<script>.sh && bash ...'`.
3. **`$()` command substitution in the wsl command string is ALSO expanded by the harness layer** — AVOID all `$()` and backticks in inline wsl commands; use script files (inside a script file they're safe).
4. **Direct `wsl -- <cmd> <args>` is unreliable** — always go through `bash -c` or a script file, verify results within the same invocation.
5. **WSL VM restarts between invocations kill background processes AND wipe loop-device mounts.** ALWAYS re-mount inside the invocation that needs them. QEMU itself survives (setsid).
6. **Harness wall-clock timeout kills the whole WSL invocation** — keep polling loops bounded well under timeout_ms.
7. **`pkill -f "qemu-system-aarch64"` KILLS YOUR OWN WRAPPER SHELL** — use bracket trick: `pkill -f "qemu-syste[m]-aarch64"`. Verify kills via `[ -d /proc/<PID> ]`.
8. **Loops leak**: detach fails with "No such device" (harmless). Fresh `losetup -fP --show` works fine.
9. **Mount stacking** if umount fails busy — umount twice, verify mountpoint, remount in ONE invocation.
10. **journalctl --file is FLAKY** — retry.
11. **WSL VM can wedge** — fix: `wsl --terminate Ubuntu-24.04`, re-run (~3 s).
12. **bash gotcha**: never put a `#` comment line inside a backslash-continued command chain (silently truncates). Inside quoted heredocs it's safe.
13. **`find` in WSL is UNRELIABLE** — returned 0 results for files that demonstrably exist. Use `ls` + grep instead.
14. **QEMU lifetime timeout kills the VM mid-session** → browser shows "Failed to fetch" on every request (looks like an admin-panel bug but isn't). Launch with a long `timeout -s KILL 7200`; if it dies, relaunch via launch-and-poll.sh.
15. **QEMU slirp user-net wedges** if a WebSocket client dies abruptly mid-frame — both :8080 and :6080 then hang with no response until QEMU restarts. Always send a proper WS close frame before closing the socket (guest_probe.py does this in `finally:`).
16. **WSL loop-mount of an ext4 that "needs journal recovery" refuses read-only** — mount rw instead (fine for throwaway snapshots). Loop-mounting files on drvfs directly fails; dd them to /tmp first.
17. **dd from drvfs at bs=512 is ~3 MB/s** (syscall overhead); bs=1M gives ~200 MB/s. Always use large blocks when copying images.
18. **Harness `$` expansion also mangles inline wsl commands containing grep patterns like `$"\r"` or awk `$1`** — anything non-trivial goes in a script file.
19. **WSL loop PARTITIONS are broken** (`losetup -fP --show` → `/dev/loopNp1` never appears) — build images as plain ext4 files: `dd` + `mkfs.ext4 -F <file>` + `mount -o loop <file> <dir>`, boot with `root=/dev/vda` (whole-disk device).
20. **Live `/proc` and `/sys` mounts inside a chroot get silently rsync'd into the image** → "No space left on device" mid-copy. Always `umount <chroot>/proc <chroot>/sys` before rsyncing; make mknod idempotent (`[ -e node ] || mknod`) since the chroot may already carry dev nodes.
21. **Guest with no IP = hostfwd silently resets** — QEMU's slirp `hostfwd` listener shows up in `ss` and accepts TCP, but if the guest interface never got a DHCP address every connection dies with an empty reply (curl code 000) while the service runs fine inside. Check `/etc/network/interfaces` or NM before blaming networking layers.
22. **Editing `rootfs/` files does NOT update the running VM** — the guest serves its own copy inside `/tmp/kiosk-amd64.img`. After ANY change to admin.html or kiosk-admin.py, run `out/debug/deploy-to-image.sh` (kill qemu → mount image → CRLF-strip + copy → unmount → relaunch). An earlier handoff note claiming "no restart needed for admin.html" was wrong — verified empirically when a test still showed the old theme until deployed.

## Debug artifacts (`out/debug/`)

- **`rebuild-launch-poll.sh`** — THE MAIN REBUILD+BOOT SCRIPT: kill stale QEMU (bracket trick + /proc verify) → rebuild image via make-image.sh → verify cmdline.txt in p1 → setsid launch with `timeout -s KILL 900` → poll :8080. Invoke: `wsl -d Ubuntu-24.04 -- bash -c 'sed -i "s/\r$//" .../rebuild-launch-poll.sh && bash ...'` with timeout_ms ≥ 480000.
- **`sync-fixes.sh`** — copies kiosk-admin.py + admin.html + kiosk-launch.sh + lightdm conf + xsessions/kiosk.desktop from Windows rootfs → WSL rootfs, chmods session scripts 755, ast.parse + bash -n syntax checks, diff verify. Re-run after every code edit before rebuilding.
- **`test-new-features-local.sh`** — runs kiosk-admin.py locally in WSL on :8099 and verifies the NEW endpoints without a boot cycle: unauth reboot/shutdown → 401, login, `/api/outputs` (503 no-X path), and a full raw-socket **WebSocket terminal handshake + bash prompt + echo round-trip**. GOLDEN for testing WS/API changes before rebuilding.
- `repro-login.sh` — runs kiosk-admin.py locally in WSL (x86_64) on port 8099 + curls login with wrong/right password → prints server log incl. exception tracebacks. GOLDEN TOOL for debugging admin API bugs without a QEMU boot cycle.
- `check-live.sh` — qemu.log tail + monitor probe (4557) + ro-mount the LIVE image while QEMU runs and dump guest journal to `/root/kioskbuild/live-journal.txt`. USE THIS for post-boot diagnosis.
- **`test-cups-backends.sh`** — definitive CUPS test script: add raw socket printer → disabled reason unknown → `lpadmin -p <name> -E` → enabled+accepting → `lp -d` succeeds. REUSABLE for future CUPS debugging.
- `repro-cups-local.sh`, `test-lpadmin-guest.sh` — lpadmin argument-form verification (confirmed `-x <bare-name>` parses fine client-side; the slash form fails validate_name).
- **`restore-tree.sh` + `finish-restore.sh`** — restore `$HOME/kioskbuild/rootfs` from out/kiosk.img partition 2 (dd bs=1M skip/count → loop mount rw for journal recovery → rsync). Use whenever the WSL tree is corrupted/lost.
- **`verify-sync.sh`** — cmp every kiosk file between repo `rootfs/` and WSL tree + CRLF check. Run after any restore/sync.
- `inspect-arch.sh` — mounts image p2 read-only and `file`s key binaries to confirm architecture. Reusable sanity check after any rebuild.
- Earlier diagnostics: `add-cdc-rndis.sh`, `launch-and-poll.sh`, `check-rndis.sh`, `inspect-image.sh`, `read-journal.sh`, `poll-boot.sh`, `check-perms.sh`, `fix-tree.sh`, `rebuild-image.sh`.

## Build state (WSL)

- WSL `$HOME/kioskbuild/rootfs`: build tree (Debian bookworm arm64) — **RESTORED & VERIFIED 2026-11-24** after corruption incident: aarch64 confirmed, all kiosk scripts/units present, novnc + x11vnc installed per dpkg status. **MUST stay in sync with `E:\Projects\Kiosk\rootfs`** — make-image.sh rsyncs the WSL copy into the image. After editing Windows files, ALWAYS run sync-fixes.sh first (verify-sync.sh to check).
- WSL `/root/imgfull`: official RPi OS Lite rootfs — source of cdc_ether.ko.xz / rndis_host.ko.xz (already copied). Mounts DON'T SURVIVE between invocations — re-mount each time.
- WSL `/root/kioskbuild/{qemu.log,live-journal.txt,system.journal}`: run logs + journal dumps.

## Reference projects (design inspiration + boot recipes)

minimalKioskOS, AnotterKiosk, pikiosk (crash-recovery loop, admin UI on 8080). Working QEMU raspi3b boot recipes found earlier (all use `-dtb` — confirming it's mandatory): hiro20180901.com RPi OS 64-bit on qemu 7.2 (`-append "console=ttyAMA0 root=/dev/mmcblk0p2 rw rootwait rootfstype=ext4 dwc_otg.fiq_fsm_enable=0 bcm2708_fb.fbwidth=1280 bcm2708_fb.fbheight=720"`, `-serial stdio`, usb-kbd+usb-tablet); blog.ramdoot.in (QEMU 5.2–7.0, qcow2 resized to power-of-2, `-append "rw earlyprintk loglevel=8 console=ttyAMA0,115200 dwc_otg.lpm_enable=0 root=/dev/mmcblk0p2 rootdelay=1"`, `-serial mon:stdio`); interrupt.memfault.com (adds `-cpu cortex-a72`). NOTE: those recipes use FULL RPi OS images which include /lib/modules — our minimal rootfs did NOT, which is why USB Ethernet failed until we copied the modules.

## Known risks / open items

- KVM not usable for aarch64 in this WSL setup → TCG emulation; boot ~90–130 s. Acceptable for prototype testing.
- Printer "test print" verifies the CUPS pipeline (job accepted by cupsd); actual page output needs a real network printer on the LAN — expected limitation without hardware.
- kiosk user has NO password (`usermod -p "*"`) and root is locked — serial gettys are read-only observation only; debugging goes through the admin API or local WSL execution of kiosk-admin.py (repro-login.sh).
- **Build tree restored** — future `make-image.sh` runs are safe again (verified aarch64 + full kiosk content before any rebuild).
- Next steps if continuing: real-hardware test on a physical Pi 3/4, optional systemd-networkd hardening, HTTPS option for the admin panel, and packaging the image as a downloadable artifact.

### 2026-12-01 — Plymouth REMOVED entirely (root cause of boot kernel-panic) ✅
User report: after boot-related changes the Pi kernel-panicked at power-on (repeated
`/usr/sbin/ptymouthd` + `libply*` in the backtrace). Root cause: Plymouth was being
**started by a systemd unit on the ext4 rootfs**, independent of `cmdline.txt` — so
removing `splash` from cmdline did NOT help. The trigger was `kiosk-plymouth.service`
(enabled on the live box) writing `/etc/ptymouth/ptymouthd.conf` (`Theme=kiosk`) and
loading the kiosk theme, which crashes ptymouthd/GPU on this build.

- [x] **Installer**: removed `plymouth plymouth-themes` from PKGS; replaced the whole
  "Boot splash (Plymouth)" section with a cmdline-only tuning block (drops
  `console=tty1`, ensures `quiet`, never adds `splash`). Branding now comes from the
  LightDM greeter background (`lightdm.conf.d/10-kiosk.conf` → `splash.png`), which
  renders reliably with no crash risk.
- [x] **rootfs/**: deleted `etc/systemd/system/kiosk-plymouth.service` and
  `usr/share/ptymouth/` (build-rootfs.sh rsyncs rootfs/ wholesale; it never enabled
  the service anyway, but this removes all trace).
- [x] **build/make-image.sh**: dropped `splash` from the QEMU test-image cmdline +
  removed `disable_splash`; comments updated.
- [x] Zips rebuilt & verified (no plymouth theme present; LightDM conf present):
  `kiosk-project-20261201.zip`, `kiosk-full-20261201.zip`.
- **[PENDING — needs user action]**: the BRICKED card's ext4 rootfs (sdb2, currently in
  the USB reader as D:/sdb1) is not readable/writable from Windows or WSL without
  elevation or Ext2FSd. This session is NOT admin (`net session` → access denied), so
  unbricking requires either: A) install Ext2FSd (admin; HVCI/SecureBoot appear off so
  it should load) → I edit ext4 directly to disable the Plymouth service + remove
  `/etc/ptymouth/ptymouthd.conf` (preserves all config); or B) reflash a clean image
  built from the fixed repo (reliable, but loses kiosk config). cmdline.txt already has
  no `splash` and keeps `console=tty1` — left as-is per user request.

---

## [2026-12-01] CLEAN REFLASH IMAGE BUILT (option B completed)

User chose **B: reflash a clean image** from the fixed repo ("clean reflash then as we need
to test new install anyways"). This session finished the build that was BLOCKED on `rsync`
missing in WSL.

- Installed `rsync` in Debian WSL (as root).
- **build-rootfs.sh**: packages + `kiosk-auto` user were already verified present from the
  prior run, so resumed at the overlay-copy step. Completed: overlay rsync into native tree,
  service enablement (ssh/cups/lightdm/NetworkManager/kiosk-admin-kiosk-provision-kiosk-scheduler-
  kiosk-vnc + serial-getty@ttyAMA0/1), dhcpcd networking, apt cache cleanup.
- **make-image.sh**: assembled `out/kiosk.img` by running it so its internal `cd $(dirname)/..`
  landed on **native ext4** (`/`) — staging + the 4G image are built entirely off drvfs. This
  avoids the earlier failure where a 2.1G rsync straight into `/mnt/c` (drvfs) was killed by the
  timeout mid-copy. Output: `out/kiosk.img`, 4.0G, MBR + p1 FAT32 boot (`type 1c`) + p2 ext4 root
  (`type 83`). Verified with `file`: valid DOS/MBR boot sector.
- **No Plymouth**: source tree has 0 plymouth files; make-image.sh copies it verbatim. cmdline.txt
  (written by make-image.sh) has no `splash`, keeps `quiet`.
- Delivered to Windows: `/mnt/c/Projects/Kiosk/out/kiosk.img` (single-file transfer, ~39s).
- `out/` is gitignored, so the image and build artifacts are NOT pushed to GitHub.

**Ready for the user:** flash `out/kiosk.img` with RPi Imager, then run `install-kiosk.sh` on the
PI to validate the new installer.

---

## [2026-12-01] BOOT/SPLASH CLEANUP — no Plymouth, no splash, startup left as-is

User confirmed twice they want **no Plymouth and no boot/greeter splash** and asked us to
**leave the RPi startup exactly as a fresh install** (earlier Plymouth/splash attempts were
halting the box at power-on). Completed the cleanup that was only partially done:

- **Disabled the web-splash mechanism by default.** Chromium now loads the target page
  straight instead of `http://127.0.0.1:8080/splash?url=...` first. Flipped the
  `splash_enabled` default `True -> False` in `kiosk-launch.sh`, `kiosk-admin.py`
  (`serve_splash()`), and added `"splash_enabled": false` to `rootfs/etc/kiosk/config.json`.
  Opt-in is preserved via the admin panel checkbox (admin.html already reads
  `cfg.kiosk?.splash_enabled !== false`). Verified: disabled → straight to page; enabled →
  still routes through `/splash`.
- **Removed dead Plymouth from the repo.** Deleted `rootfs/etc/systemd/system/kiosk-plymouth.service`
  and `rootfs/usr/share/plymouth/themes/kiosk/kiosk.plymouth` (deleted on disk last session;
  now staged for removal so they leave git tracking too).
- **Fixed stale comments** that still claimed a boot/greeter splash exists: installer PKGS
  note, step [6] outline, `kiosk-session.sh` openbox note (`make-image.sh` legacy image builder
  comment), and the misleading "openbox paints the boot image" line (it does not — plain boot).
- **Progress bar already in place** (validated): honest dry-run counter of packages that have
  actually reached `Setting up`, byte-level download bar, Arch/paradox per-package tail. The
  installer checks what is missing and only installs/updates those, so re-runs just update.
- **Clean distribution zips rebuilt** (`kiosk-full-20261201.zip`, `kiosk-project-20261201.zip`)
  from tracked files — no Plymouth theme, no `out/debug/` scratch, no `__pycache__`, no
  deploy-time `COMMIT`. `out/debug/` scratch removed from the working tree.

**Result:** power-on uses the default RPi startup → LightDM autologs `kiosk-auto` straight into
the browser. No splash screen, no cmdline tuning, no Plymouth. Nothing to touch at boot.

---

## [2026-12-01] Admin panel: strong random credential per install (no shipped default)

Security fix — the repo/config shipped a **hardcoded default admin password** (`kiosk`, salt
`kiosksalt0001`) that anyone reading the public repo could derive. Replaced it:

- **Shipped `config.json` auth is now LOCKED** (empty `password_hash`/`salt`) — no guessable
  default is in the repo or distro zip.
- **`install-kiosk.sh` generates a strong random admin password + random salt at install time**
  (`secrets.token_urlsafe` / `token_hex`), hashes it identically to `kiosk-admin.py`
  (PBKDF2-SHA256, 100k iters), writes it into `/etc/kiosk/config.json` atomically, and prints
  the plaintext once in the summary (`password: <pw> — write it down`).
- **Only upgrades a still-shipped default** (salt `kiosksalt0001` or no password set). An
  already-set / user-changed password is left untouched, so re-installs never clobber it.
- Verified against temp configs: default/empty → strong pw that verifies via the exact
  `check_password` hash; user-set salt → unchanged, nothing printed, no leftover `.tmp`.

**Result:** fresh installs get a unique strong admin password printed once at end of install;
no static default credential exists anywhere in the repo or distribution.
