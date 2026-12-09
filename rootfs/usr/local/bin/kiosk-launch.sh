#!/bin/bash
# Launch the kiosk browser according to /etc/kiosk/config.json.
# Reads config with python3 (stdlib json), waits for network, applies
# per-output display settings via xrandr (multi-monitor aware; legacy
# single-display fields still work as a fallback), then execs Chromium
# in --kiosk mode.

CONFIG=/etc/kiosk/config.json

# Chromium baseline flags — single source of truth. Reused by run_chromium() and
# rebuilt identically by the idle-timeout wrapper (exported newline-joined so the
# provisioning python below can reproduce the exact launch without duplicating it).
CHROMIUM_BASE_FLAGS=(
  --kiosk --no-sandbox --no-first-run --no-default-browser-check --noerrdialogs
  --disable-session-crashed-bubble --disable-infobars --hide-scrollbars
  --disable-gpu --enable-low-end-device-mode --disable-dev-shm-usage
  --disable-background-networking --disable-component-update --disable-breakpad
  --disable-logging --log-level=3 --disable-pings
  --disable-default-apps --disable-sync-preferences --disable-renderer-backgrounding
  --disable-background-timer-throttling --disable-features=Translate,MediaRouter
  # Localhost-only debugging endpoint so idle mode can read Chromium's real URL
  # and only return home when it's actually on a different page (not reload a
  # page already on home). Binds to 127.0.0.1 — never reachable off the device.
  --remote-debugging-port=9222
  # Use the plain-text "basic" password store instead of GNOME keyring / Secret
  # Service. The kiosk autologin account has a LOCKED password (usermod -p '*'),
  # so its Default Keyring can never be unlocked; Chromium's Secret Service
  # request would otherwise show an impossible-to-clear unlock modal that blocks
  # the whole session. --password-store=basic stops Chromium from touching it.
  --password-store=basic
)
# Deterministic single profile dir so Chromium's singleton lock stays stable
# across relaunches and never reports "another computer" after a hostname change
# or an in-place update (which otherwise leaves a stale lock from the old host).
# Whole Chromium profile lives in RAM (/run/chromium-profile): on a kiosk nothing
# needs to persist across reboot, and this is the single biggest win for SD-card
# wear — cache, cookies, history and LocalStorage all stop writing to the card.
# The dir is pre-created world-writable at boot by /etc/tmpfiles.d/chromium-kiosk.conf
# (and re-created immediately by the updater via systemd-tmpfiles), so it always
# exists before Chromium launches.
CHROMIUM_USER_DATA_DIR="/run/chromium-profile"
mkdir -p "$CHROMIUM_USER_DATA_DIR"
export CHROMIUM_USER_DATA_DIR
# Append --user-data-dir to the baseline so run_chromium() and the generated idle
# wrapper both launch Chromium against the same profile (single source of truth).
CHROMIUM_BASE_FLAGS+=(--user-data-dir="$CHROMIUM_USER_DATA_DIR")
# Bound the in-RAM cache so it can't grow unbounded under memory pressure; it lives
# inside the profile above (also RAM). Kept in the exported baseline so the idle
# relaunch wrapper uses the same limit (single source of truth).
CHROMIUM_BASE_FLAGS+=(--disk-cache-size=268435456)
# Page-chrome remover extension: hides third-party nav bars / headings /
# action buttons on kiosk pages. Loaded only when the extension dir exists
# (deployed via self-update) so a missing/broken dir never breaks launch.
PAGE_CHROME_DIR="/usr/local/share/kiosk/page-chrome"
if [ -d "$PAGE_CHROME_DIR" ]; then
  CHROMIUM_BASE_FLAGS+=(--load-extension="$PAGE_CHROME_DIR")
fi
export KIOSK_CHROMIUM_BASE_FLAGS="$(printf '%s\n' "${CHROMIUM_BASE_FLAGS[@]}")"
# Browser executable — single source of truth shared by run_chromium() and the
# generated idle wrapper (which otherwise only had the flags, no binary). Prefer
# Thorium, a Chromium fork that renders identically but is faster on Pi (SIMD/LTO
# builds); fall back to Chromium so a device that has not installed Thorium yet
# still launches. Resolved here so launcher changes reach running devices via
# self-update without needing a reinstall.
# Browser preference from /etc/kiosk/config.json — "thorium" by default,
# "chromium" optional. Read directly here (before the config heredoc below) so
# the resolved binary is exported for the idle wrapper before it runs. Missing
# or unreadable defaults to Thorium. Candidate order follows the preference; the
# first existing path wins, always falling back to Chromium.
_BROWSER_PREFER="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); v=str((d.get("kiosk") or {}).get("browser") or "thorium").lower(); print(v if v in ("thorium","chromium") else "thorium")' "$CONFIG" 2>/dev/null)"
if [ "$_BROWSER_PREFER" = "chromium" ]; then
    BROWSER_CANDIDATES="/usr/bin/chromium /opt/thorium/thorium /usr/bin/thorium"
else
    BROWSER_CANDIDATES="/usr/bin/thorium /opt/thorium/thorium /usr/bin/chromium"
fi
CHROMIUM_BIN=""
for _c in $BROWSER_CANDIDATES; do
    [ -x "$_c" ] && { CHROMIUM_BIN="$_c"; break; }
done
[ -n "$CHROMIUM_BIN" ] || CHROMIUM_BIN="/usr/bin/chromium"
export KIOSK_CHROMIUM_BIN="$CHROMIUM_BIN"
# Port Chromium listens on for the local debugging endpoint (see above). Kept in
# sync with --remote-debugging-port so idle mode queries the right port.
export KIOSK_CHROMIUM_DEBUG_PORT="9222"

eval "$(python3 - "$CONFIG" <<'PYEOF'
import json, shlex, sys
try:
    with open(sys.argv[1]) as f:
        cfg = json.load(f)
except Exception:
    cfg = {}
k = cfg.get("kiosk", {}) or {}
d = cfg.get("display", {}) or {}
import os, urllib.parse
url = str(k.get("url") or "about:blank")
pages = k.get("pages") if isinstance(k.get("pages"), list) else []
pages = [str(p).strip() for p in pages if str(p).strip()]
if not pages and url != "about:blank":
    pages = [url]
elif not pages:
    pages = ["about:blank"]
# Optional boot screen: shown fullscreen before page 1 loads. Disabled by
# default — startup is left plain per the build policy (no splash). The admin
# server decides which design to serve — the uploaded boot image if one is set,
# otherwise the built-in splash. Only page 1 gets it; rotation swaps
# straight between pages.
# SPLASH_FIRST: when the boot splash is active this holds its local URL.
# The launcher uses it to skip the blocking network gate entirely — Chromium
# starts immediately on the local splash page (no network needed) and the
# splash itself polls the real URL until it answers, then hands over. That
# keeps the kiosk visually ready within seconds of power-on even when WiFi
# is slow or down.
splash_first = ""
if k.get("splash_enabled", False) and pages[0] != "about:blank":
    port = os.environ.get("KIOSK_ADMIN_PORT", "8080")
    target = urllib.parse.quote(pages[0], safe="")
    pages[0] = "http://127.0.0.1:%s/splash?url=%s" % (port, target)
    splash_first = pages[0]
print("SPLASH_FIRST=%s" % shlex.quote(splash_first))
print("PAGES=(%s)" % " ".join(shlex.quote(p) for p in pages))
try:
    if k.get("rotate_seconds") is not None:
        rot_sec = float(k["rotate_seconds"])
    else:  # legacy minute-based configs
        rot_sec = float(k.get("rotate_minutes") or 0) * 60
except (TypeError, ValueError):
    rot_sec = 0
if not (0 <= rot_sec <= 86400):
    rot_sec = 0
print("ROTATE_SEC=%d" % int(rot_sec))
flags = " ".join(shlex.quote(x) for x in (k.get("browser_flags") or []))
print("BROWSER_FLAGS=(%s)" % flags)
# Optional page override: write the custom CSS to a fixed path and tell
# Chromium to apply it globally via --user-stylesheet-file, so configured
# selectors can hide website chrome (e.g. a top nav bar). This is the flag
# Chromium actually honors for a global user stylesheet; --style= is ignored.
# config.json is the single source of truth — the file is (re)written on every
# launch/restart.
page_css = str(k.get("page_css") or "").strip()
# The toggle gates the override: CSS only applies when BOTH enabled AND non-empty.
page_css_enabled = k.get("page_css_enabled", False) is not False
css_path = "/usr/local/share/kiosk/custom.css"
css_enabled = 0
if page_css_enabled and page_css:
    # Write to a writable location so the override survives regardless of
    # directory ownership. Prefer the shared path (installed & chown'd by the
    # installer); fall back to the autologin user's home if that dir is not
    # writable — self-healing, no root needed.
    for cand in (css_path, os.path.expanduser("~/.local/share/kiosk/custom.css")):
        try:
            os.makedirs(os.path.dirname(cand), exist_ok=True)
            with open(cand, "w") as f:
                f.write(page_css)
            css_path = cand
            css_enabled = 1
            break
        except OSError:
            continue
print("PAGE_CSS_ENABLED=%d" % css_enabled)
print("PAGE_CSS_FILE=%s" % shlex.quote(css_path))
if css_enabled:
    print("PAGE_CSS_ARGS=(%s)" % ("--user-stylesheet-file=" + shlex.quote(css_path)))
else:
    print("PAGE_CSS_ARGS=()")
# --- idle-timeout: return the browser to its home page after N seconds of no
# input. Home is the configured URL (raw, no splash wrapper). The Chromium flags
# come from KIOSK_CHROMIUM_BASE_FLAGS (single source of truth) so idle mode launches
# an identical browser. A stdlib detector (kiosk-idle.py) owns the lifecycle.
import os as _os
_base = [x for x in (_os.environ.get("KIOSK_CHROMIUM_BASE_FLAGS") or "").split("\n") if x]
try:
    _idle = int(float(k.get("idle_timeout") or 0))
except (TypeError, ValueError):
    _idle = 0
if _idle < 0:
    _idle = 0
_home = url
_idle_wrapper = "/usr/local/share/kiosk/idle-home-launch.sh"
# Prepend the Chromium executable — _base only holds flags, so without this the
# generated idle wrapper ran `exec <flags>` with no binary and never launched.
_chromium_bin = os.environ.get("KIOSK_CHROMIUM_BIN", "/usr/bin/chromium")
_launch = " ".join([shlex.quote(_chromium_bin)] + [shlex.quote(a) for a in (_base + [x for x in (k.get("browser_flags") or [])])])
if css_enabled:
    _launch += " " + shlex.quote("--user-stylesheet-file=" + css_path)
_xauth = _os.environ.get("XAUTHORITY") or _os.path.expanduser("~/.Xauthority")
try:
    with open(_idle_wrapper, "w") as _f:
        _udd = _os.environ.get("CHROMIUM_USER_DATA_DIR", "")
        _preamble = ""
        if _udd:
            _preamble = ("mkdir -p '%s' && rm -f '%s'/Lock '%s'/SingletonLock "
                         "'%s'/SingletonProfileLockedFile '%s'/SingletonCookie "
                         "'%s'/SingletonGatewayPortFile '%s'/SingletonWakeLockFile 2>/dev/null || true\n") % ((_udd,) * 7)
        _f.write("#!/bin/bash\n# Auto-generated by kiosk-launch.sh — launches Chromium on the home page for idle-timeout mode.\nexport DISPLAY=:0\nexport XAUTHORITY=\"%s\"\n%sexec %s \"$1\"\n" % (_xauth, _preamble, _launch))
    _os.chmod(_idle_wrapper, 0o755)
except OSError:
    _idle_wrapper = ""
print("IDLE_TIMEOUT=%d" % _idle)
print("HOME_WRAPPER=%s" % shlex.quote(_idle_wrapper))
print("HOME_URL=%s" % shlex.quote(_home))
# Build the xrandr argument list from display.outputs (multi-monitor).
# Without an outputs map, fall back to the legacy single-display fields,
# applied to the first connected output (resolved in bash below via the
# __FIRST__ placeholder).
outs = d.get("outputs") if isinstance(d.get("outputs"), dict) and d.get("outputs") else None
legacy = 0
if not outs:
    legacy = 1
    rot = d.get("rotation", 0)
    try:
        rate = int(d.get("refresh_rate", 60))
    except (TypeError, ValueError):
        rate = 60
    outs = {"__FIRST__": {
        "enabled": True,
        "resolution": str(d.get("resolution") or "1920x1080"),
        "refresh_rate": rate,
        "rotation": rot if rot in (0, 90, 180, 270) else 0,
    }}

ROT_NAMES = {0: "normal", 90: "right", 180: "inverted", 270: "left"}
parts = []
for name, o in outs.items():
    if not isinstance(o, dict):
        continue
    parts += ["--output", shlex.quote(name)]
    if not bool(o.get("enabled", True)):
        parts.append("--off")
        continue
    res = str(o.get("resolution") or "1920x1080")
    try:
        rate = int(o.get("refresh_rate") or 60)
    except (TypeError, ValueError):
        rate = 60
    rot = ROT_NAMES.get(int(o.get("rotation") or 0), "normal")
    parts += ["--mode", shlex.quote(res), "--rate", str(rate), "--rotate", rot]
    pos = o.get("pos")
    if isinstance(pos, (list, tuple)) and len(pos) == 2:
        parts += ["--pos", "%sx%s" % (int(pos[0]), int(pos[1]))]

print("LEGACY=%d" % legacy)
print("XRANDR_PARTS=(%s)" % " ".join(parts))
# --- cursor auto-hide (unclutter): configurable via display.cursor_* --------
_autohide = bool(d.get("cursor_autohide", True))
try:
    _cis = int(float(d.get("cursor_idle_seconds", 30) or 0))
except (TypeError, ValueError):
    _cis = 30
if _cis < 0:
    _cis = 0
print("CURSOR_AUTOHIDE=%d" % (1 if _autohide else 0))
print("CURSOR_IDLE_SECONDS=%d" % _cis)
PYEOF
)"

# --- network gate ---------------------------------------------------------
# Skipped entirely when the boot splash is active: Chromium launches right away
# on the local splash page and that page polls the real URL until it answers.
# Without a splash we still gate here, so the browser never opens on an error
# page while WiFi is still associating.
if [ -z "${SPLASH_FIRST:-}" ]; then
# Stage 1: wait for a global IPv4 address (WiFi association + DHCP), max ~60 s.
for i in $(seq 1 30); do
    ip -4 addr show scope global 2>/dev/null | grep -q inet && break
    sleep 2
done
# Stage 2: an address alone is not enough — Chromium also needs working DNS and
# outbound connectivity, otherwise its first load fails with "no internet" and
# stays failed until the idle rehome fires. Probe DNS resolution + a TCP connect
# to a public resolver, max ~30 s, then launch regardless (a stale error page is
# better than a black screen when WiFi is genuinely down).
_net_ready() {
    getent hosts deb.debian.org >/dev/null 2>&1 &&
        timeout 3 bash -c 'exec 3<>/dev/tcp/1.1.1.1/53' 2>/dev/null
}
for i in $(seq 1 15); do
    _net_ready && break
    sleep 2
done
fi

# --- apply display settings (best effort; xrandr may not be ready yet) ----
export DISPLAY=:0
export XAUTHORITY="$HOME/.Xauthority"
if [ "${LEGACY:-0}" = "1" ]; then
    FIRST=$(xrandr --query 2>/dev/null | awk '/ connected/ {print $1; exit}')
    if [ -n "$FIRST" ] && [ ${#XRANDR_PARTS[@]} -gt 0 ]; then
        ARGS=()
        for a in "${XRANDR_PARTS[@]}"; do
            ARGS+=("${a/__FIRST__/$FIRST}")
        done
        xrandr "${ARGS[@]}" 2>/dev/null || true
    fi
elif [ ${#XRANDR_PARTS[@]} -gt 0 ]; then
    xrandr "${XRANDR_PARTS[@]}" 2>/dev/null || true
fi

# --- auto-hide the mouse pointer after idle -------------------------------
# unclutter ships with the kiosk stack. Hide the cursor after CURSOR_IDLE_SECONDS
# of no movement (configurable via display.cursor_idle_seconds; 0 = never hide).
# Reappears on motion. Shell & backgrounds it; pkill first avoids stacking
# duplicates on relaunch. Default stays ON at 30s for existing installs.
# idle=0 means never hide — skip unclutter entirely (cursor stays visible).
_cis="${CURSOR_IDLE_SECONDS:-30}"
if [ "${CURSOR_AUTOHIDE:-1}" = "1" ] && [ "$_cis" -gt 0 ] 2>/dev/null \
   && command -v unclutter >/dev/null 2>&1; then
    pkill -x unclutter 2>/dev/null || true
    # NOTE: this unclutter build has no -fork flag — the trailing & backgrounds it.
    unclutter -idle "${CURSOR_IDLE_SECONDS:-30}" -jitter 5 >/dev/null 2>&1 &
fi

# --- wait for the admin panel so the splash page loads immediately ---------
# Chromium's first page is http://127.0.0.1:8080/splash. If it launches before
# kiosk-admin is listening it shows a blank/error flash instead of the boot
# screen. Break as soon as the panel answers (usually already up), so there is
# no added delay in steady state.
for _i in $(seq 1 10); do
    # /api/status can take ~1s to answer (it shells out for temp/printer info),
    # so allow up to 2s per probe — a too-tight timeout makes every probe fail
    # and burns the whole loop (~30 s) before Chromium starts.
    if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:${KIOSK_ADMIN_PORT:-8080}/api/status"; then break; fi
    sleep 0.5
done

# --- launch Chromium in kiosk mode ----------------------------------------
# Baseline flags tuned for a Raspberry Pi kiosk (low RAM, small /dev/shm,
# no GPU driver headaches). Extra/override flags come from config.json
# browser_flags and are appended after these.
# Remove Chromium's stale singleton/profile lock files so a crashed or hard
# power-cycled launch (or one left under a different hostname) can't block the
# next start with the "profile appears to be in use" modal. Safe no-op when clean.
clear_chromium_locks() {
    local _d="$1"
    rm -f "$_d"/Lock "$_d"/SingletonLock "$_d"/SingletonProfileLockedFile \
          "$_d"/SingletonCookie "$_d"/SingletonGatewayPortFile "$_d"/SingletonWakeLockFile 2>/dev/null || true
    find "$_d" -maxdepth 2 -name SingletonProfileLockedFile -delete 2>/dev/null || true
}

run_chromium() {
    clear_chromium_locks "$CHROMIUM_USER_DATA_DIR"
    # Flags come from CHROMIUM_BASE_FLAGS (single source of truth); browser_flags
    # and the user-stylesheet are appended after, exactly as before.
    "$CHROMIUM_BIN" "${CHROMIUM_BASE_FLAGS[@]}" \
        ${BROWSER_FLAGS[@]+"${BROWSER_FLAGS[@]}"} \
        ${PAGE_CSS_ARGS[@]+"${PAGE_CSS_ARGS[@]}"} \
        "$1"
}

if [ "${IDLE_TIMEOUT:-0}" -gt 0 ] && [ -n "${HOME_WRAPPER:-}" ]; then
    # Idle-timeout mode: a stdlib detector (kiosk-idle.py) keeps Chromium on the
    # home page and returns it there after N seconds of no input, self-healing on
    # crash. It owns the browser lifecycle, so we exec it — this launcher never
    # returns, which means the LightDM session won't relaunch us until shutdown.
    IDLE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/kiosk-idle.XXXXXX")"
    echo 0 > "$IDLE_DIR/chrome.pid"
    # Boot splash in idle mode: show it on the FIRST launch only; every later
    # launch (crash self-heal) and every idle rehome goes straight to home.
    _splash_args=()
    if [ -n "${SPLASH_FIRST:-}" ]; then
        _splash_args=(--splash-url "$SPLASH_FIRST")
    fi
    exec python3 /usr/local/bin/kiosk-idle.py --idle "$IDLE_TIMEOUT" \
        --wrapper "$HOME_WRAPPER" --dir "$IDLE_DIR" ${_splash_args[@]+"${_splash_args[@]}"}
fi

if [ "${ROTATE_SEC:-0}" -gt 0 ] && [ ${#PAGES[@]} -gt 1 ]; then
    # Page rotation: show each page for ROTATE_SEC seconds, then swap to the
    # next. If Chromium exits before the timer fires (crash) we move on to
    # the next page immediately — self-healing.
    i=0
    while :; do
        run_chromium "${PAGES[$i]}" &
        pid=$!
        sleep "$ROTATE_SEC" &
        tid=$!
        wait -n "$pid" "$tid" 2>/dev/null || true
        if kill -0 "$pid" 2>/dev/null; then
            # Timer fired — close this page and swap to the next one.
            kill "$pid" 2>/dev/null || true
            for _ in $(seq 1 5); do
                kill -0 "$pid" 2>/dev/null || break
                sleep 1
            done
            kill -9 "$pid" 2>/dev/null || true
        fi
        # Chromium crashed before the timer — go straight to the next page.
        kill "$tid" 2>/dev/null || true
        wait "$pid" 2>/dev/null; wait "$tid" 2>/dev/null
        i=$(( (i + 1) % ${#PAGES[@]} ))
    done
else
    # NOTE: plain call, NOT `exec` — bash's exec builtin does not resolve
    # shell functions ("exec: run_chromium: not found", rc=127). The script
    # exits right after anyway; its exit status is Chromium's.
    run_chromium "${PAGES[0]}"
fi
