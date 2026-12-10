#!/usr/bin/env python3
"""Kiosk admin web panel.

Stdlib-only HTTP server exposing a password-protected JSON API and a small
HTML UI for configuring the kiosk: target URL, display settings, network
printers (CUPS), and system status. Runs as root via systemd; all state
lives in /etc/kiosk/config.json (single source of truth).

Endpoints:
  GET    /                     admin UI (admin.html)
  GET    /demo                 demo kiosk page used for testing
  GET    /admin.css            admin panel stylesheet (external asset)
  GET    /admin-ui.js          admin panel JavaScript (external asset)
  POST   /api/login            {"password": "..."}          -> session cookie
  POST   /api/logout           invalidate session
  GET    /api/config           current configuration
  PUT    /api/config           deep-merge update of one section:
                               {"section": "kiosk", "value": {...}}
  GET    /api/status           uptime, memory, browser state, printers
  POST   /api/kiosk/restart    kill chromium; session loop relaunches it
  GET    /api/printers         list CUPS printers
  POST   /api/printers/add     {"name": "...", "uri": "ipp://..."}
  DELETE /api/printers/<n>     remove printer
  POST   /api/printers/test    {"name": "..."}              send test page
  PUT    /api/password         {"current": "...", "new": "..."}
  GET    /api/outputs          xrandr outputs + available modes (multi-monitor)
  POST   /api/system/reboot    reboot the host
  POST   /api/system/shutdown  power off the host
  GET    /novnc/<path>         noVNC client files (Screen tab, auth-gated)
  POST   /api/screenshot       PNG capture of the live X display (scrot)
  GET    /api/updates/status   state + log tail of background apt runs
  POST   /api/updates/check    run `apt-get update` in the background
  POST   /api/updates/install  run `apt-get upgrade -y` in the background
  GET    /api/selfupdate/status  available (commits ahead OR newer release) + commits_ahead list + log
  GET    /api/selfupdate/commits recent commits from the update branch (sha, message, date, link)
  POST   /api/selfupdate/check   detect commits ahead of installed build (+ newer release); no changes made
  POST   /api/selfupdate/update  pull latest branch files (all commits ahead), apply, restart
  GET    /api/logs             journalctl tail for a service unit
  GET    /api/time             current time, timezone, NTP state + zone list
  POST   /api/time/set         {"timezone": "Europe/Stockholm"}
  POST   /api/time/sync        force an NTP clock sync now
  GET    /api/system/ssh       sshd enabled/active state
  POST   /api/system/ssh       {"enabled": true|false} toggle sshd
  GET    /api/config/download  full config.json as a file attachment
  POST   /api/config/upload    restore a previously downloaded config
  GET    /api/network          interfaces, active connection, IPv4, gateway, DNS
  POST   /api/network/wifi/scan     fresh Wi-Fi scan (nmcli)
  POST   /api/network/wifi/connect  {"ssid": "...", "password": "..."}
  POST   /api/network/wifi/disconnect  {"ssid": "..."} drop the link
  DELETE /api/network/wifi/<name>     remove a saved Wi-Fi profile
  GET    /api/network/ethernet        current wired mode + settings
  POST   /api/network/ethernet        {"mode": "dhcp"|"static", ...}
  GET    /api/schedule         schedule config + scheduler daemon status
  POST   /api/display/power    {"state": "on"|"off"} turn the display on/off now
  GET    /boot-image           current boot image (splash screen), public
  GET    /splash?url=...       fullscreen boot image that redirects to url,
                               public — loaded by chromium at kiosk start
  POST   /api/boot-image       upload a PNG/JPEG splash + login-screen image
  WS     /ws/terminal          interactive bash over WebSocket (auth cookie)
"""

import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.request
import urllib.error
from collections import deque


from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

# Load the scheduler module so the admin panel's manual "Turn Display ON/OFF"
# toggle uses the SAME robust blanker the scheduled events use — kernel DRM
# connector -> xrandr output -> DPMS — instead of a DPMS-only call that no-ops
# on Raspberry Pi touchscreens. Importing is side-effect free (the daemon loop
# is guarded by `if __name__ == "__main__"`); _kiosk_user() defaults safely.
import importlib.util
_KSCH_SPEC = importlib.util.spec_from_file_location(
    "kiosk_scheduler", "/usr/local/bin/kiosk-scheduler.py")
_KSCH = importlib.util.module_from_spec(_KSCH_SPEC)
_KSCH_SPEC.loader.exec_module(_KSCH)

# shared pool for fanning out independent subprocess calls — keeps /api/status
# well under the dashboard poll interval even on slow (emulated) hardware
_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="kiosk")

CONFIG_PATH = "/etc/kiosk/config.json"
WEB_ROOT = "/usr/local/share/kiosk"
PORT = int(os.environ.get("KIOSK_ADMIN_PORT", "8080"))
PBKDF2_ITERATIONS = 100_000
TOKEN_TTL = 8 * 3600
# default product version when config.json has no system.version (kept in sync
# with the value api_status reports, so self-update detection stays consistent)
_DEFAULT_VERSION = "2.6.11"

def _sessions_path():
    return "/etc/kiosk/sessions.json"

def _load_sessions():
    """Restore persisted session tokens on startup so a login survives a
    kiosk-admin restart (e.g. after a self-update). Never raises -- a missing
    or corrupt file just means everyone logs in again."""
    global _TOKENS
    now = time.time()
    fresh = {}
    try:
        with open(_sessions_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for tok, exp in data.items():
                try:
                    if float(exp) > now:
                        fresh[tok] = float(exp)
                except (TypeError, ValueError):
                    continue
    except (OSError, ValueError):
        pass
    _TOKENS.clear()
    _TOKENS.update(fresh)

def _save_sessions():
    """Persist session tokens to disk so they survive a restart."""
    try:
        os.makedirs(os.path.dirname(_sessions_path()), exist_ok=True)
        tmp = _sessions_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_TOKENS, f)
        os.replace(tmp, _sessions_path())
    except OSError:
        pass

# token -> expiry. Persisted to /etc/kiosk/sessions.json so a login survives a
# kiosk-admin restart (e.g. after a self-update); previously in-memory only.
_TOKENS = {}
_LOGIN_ATTEMPTS = []  # timestamps of failed logins (rate limit)
_SESSION_LOCK = threading.Lock()

_load_sessions()

# ---------------------------------------------------------------------------
# Background apt operations (Updates tab) — one at a time, streamed to a log
# ---------------------------------------------------------------------------
_UPDATES = {
    "state": "idle",           # idle | running | done | error
    "current": None,           # "update" | "upgrade"
    "log": deque(maxlen=400),
    "lists_updated": False,    # apt-get update succeeded at least once
    "update_kicked": False,    # auto self-heal refresh already started
    "lock": threading.Lock(),
}

# ---------------------------------------------------------------------------
# Kiosk browser update (Thorium). arm64 devices install Thorium as a standalone
# .deb from GitHub releases (the dl.thorium.rocks apt mirror is amd64-only), so
# `apt-get upgrade` never touches it. This gives the browser its own check +
# install path that streams progress into the Updates tab, reusing the same
# background-streaming pattern as the APT updater. Resolves the latest arm64 .deb
# from gz83/thorium -- the repo that actually publishes arm64 builds -- so the
# installer and updater stay on the same source. Offline-safe: no update when
# GitHub is unreachable or Thorium isn't installed.
# ---------------------------------------------------------------------------
THORIUM_REPO = "https://api.github.com/repos/gz83/thorium"

_BROWSER_UPD = {
    "state": "idle",           # idle | running | done | error
    "current": None,           # "install"
    "installed": None,         # e.g. "158.0.8127.41" or None (Chromium only)
    "latest": None,            # latest known version string or None
    "available": False,        # a newer Thorium release exists than installed
    "pct": 0,                  # 0-100 progress during an install
    "phase": "",               # human phase text ("Downloading"/"Installing")
    "log": deque(maxlen=500),
    "lock": threading.Lock(),
}

# Cache for the latest Thorium release (version + arm64 .deb URL). Kept under the
# same GH_TTL as github_latest() so repeated status polls don't burn GitHub's
# unauthenticated rate limit.
_THORIUM_CACHE = {"ver": None, "url": None, "name": None, "ts": 0.0}

# ---------------------------------------------------------------------------
# GitHub self-update (Kiosk Software section of the Updates tab) -- pulls the
# latest release from the public repo, verifies + backs up + atomically swaps
# each file, syntax-checks the new kiosk-admin.py, then restarts this service.
# Dependency-free (urllib only); offline-safe (no update if GitHub unreachable).
# ---------------------------------------------------------------------------
GITHUB_API = "https://api.github.com/repos/Zyrr3/kiosk-control"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/Zyrr3/kiosk-control/main"

# repo-relative path -> device destination. config.json is intentionally NOT
# listed so user settings survive an update.
SU_FILES = [
    ("rootfs/usr/local/share/kiosk/admin.html", "/usr/local/share/kiosk/admin.html"),
    # admin.css + admin-ui.js are the extracted stylesheet and JavaScript that
    # admin.html loads via <link>/<script src>. Ship them via self-update so UI
    # changes reach running devices without a full reinstall.
    ("rootfs/usr/local/share/kiosk/admin.css", "/usr/local/share/kiosk/admin.css"),
    ("rootfs/usr/local/share/kiosk/admin-ui.js", "/usr/local/share/kiosk/admin-ui.js"),
    ("rootfs/usr/local/share/kiosk/about.html", "/usr/local/share/kiosk/about.html"),
    ("rootfs/usr/local/share/kiosk/demo.html", "/usr/local/share/kiosk/demo.html"),
    ("rootfs/usr/local/share/kiosk/logo.svg", "/usr/local/share/kiosk/logo.svg"),
    ("rootfs/usr/local/share/kiosk/logo-mark.svg", "/usr/local/share/kiosk/logo-mark.svg"),
    ("rootfs/usr/local/share/kiosk/boot-image.png", "/usr/local/share/kiosk/boot-image.png"),
    ("rootfs/usr/local/share/kiosk/splash.png", "/usr/local/share/kiosk/splash.png"),
    ("rootfs/usr/local/share/kiosk/fonts/inter.woff2", "/usr/local/share/kiosk/fonts/inter.woff2"),
    ("rootfs/usr/local/share/kiosk/fonts/inter-tight.woff2", "/usr/local/share/kiosk/fonts/inter-tight.woff2"),
    ("rootfs/usr/local/bin/kiosk-admin.py", "/usr/local/bin/kiosk-admin.py"),
    # kiosk-scheduler.py is the daemon that enforces display auto-off/on and
    # auto-reboot. It must be listed here so the self-updater can deploy fixes
    # to it; otherwise scheduled changes never reach a running device.
    ("rootfs/usr/local/bin/kiosk-scheduler.py", "/usr/local/bin/kiosk-scheduler.py"),
    # kiosk-idle.py is the stdlib input-idle detector that returns the browser to
    # its home URL after idle_timeout seconds of no input. Deploy it via update so
    # the feature reaches running devices without a full reinstall.
    ("rootfs/usr/local/bin/kiosk-idle.py", "/usr/local/bin/kiosk-idle.py"),
    # kiosk-launch.sh controls the Chromium launch flags. Ship it via self-update
    # so flag changes (e.g. user-stylesheet / page-chrome extension) reach running
    # devices without a full reinstall.
    ("rootfs/usr/local/bin/kiosk-launch.sh", "/usr/local/bin/kiosk-launch.sh"),
    # Pre-create Chromium's whole-profile RAM dir at boot so nothing hits the SD
    # card. Ships via self-update too; systemd-tmpfiles creates /run/chromium-profile
    # on the next boot (and the updater re-creates it immediately, see below).
    ("rootfs/etc/tmpfiles.d/chromium-kiosk.conf", "/etc/tmpfiles.d/chromium-kiosk.conf"),
    # Boot speedup: full-unit shadows of systemd-user-sessions and ssh that drop
    # their After=network.target ordering (drop-ins cannot remove dependencies).
    # Needs daemon-reload to take effect on a running system (the updater does
    # one after swapping). Also removes the obsolete drop-in dir if present.
    ("rootfs/etc/systemd/system/systemd-user-sessions.service",
     "/etc/systemd/system/systemd-user-sessions.service"),
    ("rootfs/etc/systemd/system/ssh.service",
     "/etc/systemd/system/ssh.service"),
    # Page-chrome remover: an unpacked Chromium extension whose content script
    # injects !important CSS at document_start to hide third-party nav bars /
    # headings / action buttons. Deployed alongside the config-driven custom.css
    # (applied via --user-stylesheet-file) so whichever mechanism this browser
    # build actually honors removes the chrome; both are harmless if both apply.
    ("rootfs/usr/local/share/kiosk/page-chrome/manifest.json", "/usr/local/share/kiosk/page-chrome/manifest.json"),
    ("rootfs/usr/local/share/kiosk/page-chrome/inject.css", "/usr/local/share/kiosk/page-chrome/inject.css"),
]

_SELFUPDATE = {
    "state": "idle",           # idle | checking | running | done | error
    "current": None,           # "check" | "update"
    "installed_version": None,
    "latest_version": None,
    "changelog": "",
    "stage": None,                # human phase text during check/apply
    "progress": [0, 0],          # [done, total] during an apply
    "log": deque(maxlen=500),
    "lock": threading.Lock(),
    # auto-update scheduler bookkeeping (exposed via /api/selfupdate/status)
    "last_check": None,           # ISO timestamp of last check attempt
    "next_check": None,           # ISO timestamp of next scheduled auto-check
    "last_result": None,          # short summary of the last check result
}

# Cache TTL for GitHub fetches. Kept well under the unauthenticated rate limit
# (60 req/hr on api.github.com + a separate budget on raw.githubusercontent.com)
# so repeated GUI status polls within an hour make only a handful of real
# requests even without a token. A token (_gh_token) lifts this to ~5k/hr.
GH_TTL = 900  # seconds (15 min)

_GH_CACHE = {"tag": None, "body": None, "commits": None, "ts": 0.0,
             "head": None, "head_ts": 0.0, "raw": {}}
# Timestamp of the most recent GitHub fetch failure (see _gh helpers below).
# Stored in a dict so the helper functions can mutate it without `global`.
# Failures are never cached, so this stays fresh only while checks keep failing
# -- letting selfupdate_check() report "unreachable" instead of a stale
# "up to date" during a rate-limit or network blip.
_GH_ERR = {"t": 0.0}

def _gh_fail():
    """Timestamp the latest GitHub fetch failure."""
    _GH_ERR["t"] = time.time()

def _gh_ok():
    """Clear the failure marker after a successful fetch."""
    _GH_ERR["t"] = 0.0

def _gh_recently_failed(window=180):
    """True while GitHub has been failing within the last `window` seconds.
    Stays true for as long as checks keep failing, and clears once one succeeds
    (success refreshes the 2-min cache and calls _gh_ok())."""
    return _GH_ERR["t"] > 0 and (time.time() - _GH_ERR["t"]) < window

_GH_RATELIMIT = {"t": 0.0}

def _gh_ratelimit():
    """Timestamp the latest GitHub HTTP 403/429 rate-limit response, tracked
    separately from generic network failures so the UI can show a specific
    'rate limit' notice (and suggest adding a token)."""
    _GH_RATELIMIT["t"] = time.time()

def _gh_recently_ratelimited(window=180):
    """True for `window` seconds after a GitHub 403/429 rate-limit response."""
    return _GH_RATELIMIT["t"] > 0 and (time.time() - _GH_RATELIMIT["t"]) < window

def _gh_token():
    """Optional GitHub token so API/raw requests can exceed the unauthenticated
    60/hr rate limit (which otherwise causes silent 'no updates'). Read from env
    KIOSK_GITHUB_TOKEN, then /etc/kiosk/github_token. Never raises -- '' when
    absent, in which case requests fall back to anonymous access."""
    tok = os.environ.get("KIOSK_GITHUB_TOKEN", "")
    if not tok:
        try:
            with open("/etc/kiosk/github_token") as f:
                tok = f.read().strip()
        except OSError:
            tok = ""
    return tok


def _gh_headers(extra=None):
    """Common GitHub request headers, authenticated when a token is available."""
    h = {"Accept": "application/vnd.github+json", "User-Agent": "kiosk-admin"}
    tok = _gh_token()
    if tok:
        h["Authorization"] = "Bearer " + tok
    if extra:
        h.update(extra)
    return h


def _is_rate_limit(exc):
    """Best-effort: is this HTTPError a GitHub rate-limit (403/429) rather than
    some other error? Checks status, the X-Rate-Remaining header, and body text."""
    code = getattr(exc, "code", None)
    if code == 429:
        return True
    if code != 403:
        return False
    try:
        hdrs = getattr(exc, "headers", None) or {}
        rem = hdrs.get("X-Rate-Remaining")
        if rem is not None and str(rem).strip() == "0":
            return True
        body = b""
        try:
            body = exc.read() or b""
        except Exception:
            pass
        low = body.decode("utf-8", "replace").lower()
        return "rate limit" in low or "secondary rate" in low
    except Exception:
        return False


def _gh_oneshot(req, timeout=10, retries=4):
    """urllib.request.urlopen with retry+backoff on transient GitHub failures
    (rate-limit 403/429, or a 5xx). Same interface as urlopen; a final failure
    propagates so callers' existing error handling still applies. Stops a
    momentary rate-limit from silently reporting 'no updates'."""
    last = None
    for attempt in range(retries):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 500, 502, 503, 504) and attempt < retries - 1:
                last = e
                if e.code in (403, 429) and _is_rate_limit(e):
                    _gh_ratelimit()
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError as e:
            last = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last


# Where the self-update token is persisted. Kept OUT of config.json on purpose
# so it never leaks through api_config_download / api_config_upload.
_GH_TOKEN_PATH = "/etc/kiosk/github_token"

def _gh_token_write(tok):
    """Persist a GitHub token to /etc/kiosk/github_token (mode 0600) so API and
    raw-file requests exceed the unauthenticated 60/hr rate limit -- which is
    what otherwise makes 'check for updates' silently report 'up to date'.
    Returns True if a non-empty token was written, False on any failure."""
    tok = (tok or "").strip()
    try:
        os.makedirs("/etc/kiosk", exist_ok=True)
        fd = os.open(_GH_TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok + "\n")
        return bool(tok)
    except OSError:
        return False


def _gh_token_status():
    """True if a GitHub token is currently configured via any source (env or the
    persisted file). Never reveals the token itself."""
    return bool(_gh_token())


NOVNC_ROOT = "/usr/share/novnc"
_NOVNC_TYPES = {".js": "text/javascript", ".css": "text/css",
                ".png": "image/png", ".gif": "image/gif",
                ".svg": "image/svg+xml", ".html": "text/html",
                ".json": "application/json"}

# Splash page shown at kiosk start when a boot image is configured: the
# image fullscreen, redirecting to the real URL as soon as it answers.
SPLASH_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kiosk Control</title>
<style>html,body{margin:0;height:100%;background:#0b0e14;overflow:hidden}
img{display:block;width:100vw;height:100vh;object-fit:contain}</style>
</head><body>
<img src="__IMG__" alt="">
<script>
(function () {
  var target = "__URL__";
  var waitMs = __WAIT_MS__;
  function go() { window.location.replace(target); }
  // Redirect as soon as the kiosk site answers. Never force a handover just
  // because time ran out — that would navigate to an unreachable URL and land
  // on Chromium's offline error page (which then sits there until reloaded).
  // A long hard cap remains in case the site is genuinely dead.
  var HARD_CAP = Math.max(waitMs + 540000, 600000); // absolute last resort
  var timer = setInterval(function () {
    if (Date.now() >= HARD_CAP) { clearInterval(timer); go(); return; }
    // no-cors: the kiosk URL is cross-origin, so a plain fetch would always
    // reject on CORS and we'd sit until the deadline even with perfect
    // network. In no-cors mode ANY completed response resolves (opaque),
    // which is exactly the "site answers" signal we need.
    fetch(target, { cache: "no-store", mode: "no-cors" })
      .then(function () { clearInterval(timer); go(); })
      .catch(function () {});
  }, 750);
})();
</script></body></html>"""

# Built-in splash screen (design "A": centered logo + wordmark + progress bar).
# Shown at startup when no custom boot image is uploaded. The bar animates for
# ~3.5 s, the page polls the kiosk URL in the background, and as soon as both
# are done it fades out and hands over to the real page.
SPLASH_DEFAULT_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kiosk Control</title>
<style>
html,body{margin:0;height:100%;background:#0a0e1a;overflow:hidden;
  font-family:'Inter Tight','Inter',system-ui,'Segoe UI',Arial,sans-serif}
#stage{position:absolute;inset:0;display:flex;flex-direction:column;
  align-items:center;justify-content:center;transition:opacity .45s ease}
.glow{position:absolute;left:50%;top:42%;width:min(900px,120vw);height:760px;
  transform:translate(-50%,-50%);pointer-events:none;
  background:radial-gradient(closest-side,rgba(79,139,255,.30),
    rgba(34,211,238,.10) 55%,transparent 78%)}
.mark{width:96px;height:96px;margin-bottom:34px;animation:rise .8s ease both}
.wordmark{font-size:clamp(34px,4vw,46px);font-weight:700;letter-spacing:.22em;
  text-indent:.22em;color:#e8ecf7;animation:rise .8s .1s ease both}
.status{margin-top:14px;font-size:19px;color:#8b94ad;
  animation:rise .8s .2s ease both}
.barwrap{position:relative;margin-top:clamp(90px,16vh,150px);width:min(220px,40vw);
  height:6px;border-radius:3px;background:#232c44;animation:rise .8s .3s ease both}
#fill{position:absolute;left:0;top:0;height:100%;width:0%;border-radius:3px;
  background:linear-gradient(90deg,#4f8bff,#22d3ee)}
#dot{position:absolute;top:50%;left:0%;width:14px;height:14px;margin:-7px 0 0 -7px;
  border-radius:50%;background:#22d3ee;box-shadow:0 0 12px rgba(34,211,238,.8)}
.foot{position:absolute;bottom:44px;left:0;right:0;text-align:center;
  font-size:13px;letter-spacing:.15em;color:#8b94ad}
@keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
</style>
</head><body>
<div id="stage">
  <div class="glow"></div>
  <svg class="mark" viewBox="0 0 96 96" aria-hidden="true">
    <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#4f8bff"/><stop offset="1" stop-color="#22d3ee"/>
    </linearGradient></defs>
    <rect width="96" height="96" rx="24" fill="url(#g)"/>
    <g stroke="#fff" stroke-width="6" fill="none" stroke-linecap="round">
      <rect x="26" y="28" width="44" height="30" rx="5"/>
      <line x1="48" y1="64" x2="48" y2="72"/>
      <line x1="35" y1="72" x2="61" y2="72"/>
    </g>
  </svg>
  <div class="wordmark">KIOSK</div>
  <div class="status" id="status">Starting up&hellip;</div>
  <div class="barwrap"><div id="fill"></div><div id="dot"></div></div>
  <div class="foot">__HOSTNAME__ &middot; __VERSION__</div>
</div>
<script>
(function () {
  var target = "__URL__";
  var waitMs = __WAIT_MS__;
  var MIN_SHOW = 3500;                 // let the bar animation finish
  var deadline = Math.max(waitMs, MIN_SHOW);
  var start = Date.now();
  var ready = false;

  function go() {
    document.getElementById("status").textContent = "Ready";
    document.getElementById("stage").style.opacity = "0";
    setTimeout(function () { window.location.replace(target); }, 450);
  }

  // Poll the kiosk page in the background; remember when it answers.
  // no-cors: cross-origin, so a plain fetch always rejects on CORS — an
  // opaque resolved response is the "site answers" signal we need instead.
  var poll = setInterval(function () {
    fetch(target, { cache: "no-store", mode: "no-cors" })
      .then(function () { ready = true; })
      .catch(function () {});
  }, 750);

  // Animate the progress bar with a gentle ease-in-out.
  var fill = document.getElementById("fill");
  var dot = document.getElementById("dot");
  function ease(t) { return t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2; }
  (function frame() {
    var p = Math.min(1, (Date.now() - start) / MIN_SHOW);
    var w = ease(p) * 100;
    fill.style.width = w + "%";
    dot.style.left = w + "%";
    if (p < 1) requestAnimationFrame(frame);
  })();

  // Hand over once the animation is done AND the page answers. If the site
  // has not answered by the deadline we do NOT force a handover — navigating
  // to an unreachable URL lands on Chromium's offline error page, which then
  // sits on screen until something reloads it (this happened for minutes when
  // Wi-Fi took ages to associate after boot). Instead we keep showing this
  // splash with a "waiting" status and only force the handover after a long
  // hard cap, in case the site is genuinely dead.
  var HARD_CAP = 600000; // absolute last resort: 10 minutes
  var nav = setInterval(function () {
    var elapsed = Date.now() - start;
    if (elapsed >= deadline && ready) { clearInterval(poll); clearInterval(nav); go(); }
    else if (elapsed >= HARD_CAP) { clearInterval(poll); clearInterval(nav); go(); }
    else if (elapsed >= deadline) {
      var st = document.getElementById("status");
      if (st.textContent !== "Waiting for connection\u2026")
        st.textContent = "Waiting for connection\u2026";
    }
  }, 250);
})();
</script></body></html>"""


def _updates_line(line):
    with _UPDATES["lock"]:
        _UPDATES["log"].append(line)


def _run_apt_bg(kind, cmd):
    """Run an apt command in the background, streaming output to the log."""
    _UPDATES.update(state="running", current=kind)
    _updates_line("$ " + " ".join(cmd))
    rc = -1
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in p.stdout:
            _updates_line(line.rstrip("\n"))
        rc = p.wait()
    except Exception as e:  # noqa: BLE001
        _updates_line(f"error: {e!r}")
    with _UPDATES["lock"]:
        extra = {}
        if kind == "update" and rc == 0:
            # Lists are now fresh; invalidate the upgradable cache so the
            # next status poll recomputes from real data.
            extra = {"lists_updated": True, "up_ts": 0}
        _UPDATES.update(state="done" if rc == 0 else "error", **extra)
    _updates_line(f"[exit code {rc}]")
    # A system upgrade can require a reboot (kernel, libc, ...). Do it
    # automatically after a short delay so the UI can show why.
    if kind == "upgrade" and rc == 0 \
            and os.path.exists("/var/run/reboot-required"):
        _updates_line("reboot required -- restarting system in 10 s …")
        threading.Timer(10,
                        lambda: subprocess.call(["systemctl", "reboot"])).start()


def upgradable_packages(force=False):
    """Upgradable package list, cached for 60 s while idle/done so status
    polling does not re-run apt on every request (slow under emulation)."""
    now = time.time()
    if not force and _UPDATES["state"] in ("idle", "done") \
            and now - _UPDATES.get("up_ts", 0) < 60:
        return _UPDATES.get("up_list", [])
    rc, out = run(["apt", "list", "--upgradable"])
    # apt prints e.g. "pkg/name/ver arch [upgradable from: oldver]", so match
    # the prefix, not a trailing literal that never occurs in real output.
    pkgs = [l.split("/")[0] for l in out.splitlines() if "[upgradable" in l] \
        if rc == 0 else []
    with _UPDATES["lock"]:
        _UPDATES["up_ts"] = now
        _UPDATES["up_list"] = pkgs[:50]
    return pkgs[:50]


def _browser_line(line):
    with _BROWSER_UPD["lock"]:
        _BROWSER_UPD["log"].append(str(line))


def _set_browser_pct(pct, phase=None):
    with _BROWSER_UPD["lock"]:
        _BROWSER_UPD["pct"] = max(0, min(100, int(pct or 0)))
        if phase is not None:
            _BROWSER_UPD["phase"] = phase


def _thorium_ver_key(v):
    """'M158.0.8127.41' / '158.0.8127.41+deb1' -> (158, 0, 8127, 41)."""
    m = re.search(r"(\d+(?:\.\d+)*)", str(v or ""))
    if not m:
        return (0,)
    return tuple(int(x) for x in m.group(1).split("."))


def thorium_installed_version():
    """Installed Thorium version from dpkg (package name thorium-browser), or
    None when Thorium isn't installed (Chromium-only devices)."""
    rc, out = run(["dpkg-query", "-W", "-f", "${Version}", "thorium-browser"])
    if rc != 0 or not out.strip():
        return None
    return out.strip()


def thorium_latest():
    """Latest Thorium release as (version, deb_url, deb_name), cached ~15 min.
    version is the M-number without the leading 'M' (e.g. '158.0.8127.41').
    Returns (None, None, None) when GitHub is unreachable or no arm64 .deb is
    published -- never raises."""
    now = time.time()
    # Reuse the shared GitHub failure marker so a transient outage doesn't get
    # refetched on every status poll (and stays consistent with selfupdate).
    if _gh_recently_failed() or (_THORIUM_CACHE["ts"] and now - _THORIUM_CACHE["ts"] < GH_TTL):
        return _THORIUM_CACHE["ver"], _THORIUM_CACHE["url"], _THORIUM_CACHE["name"]
    try:
        req = urllib.request.Request(
            THORIUM_REPO + "/releases/latest", headers=_gh_headers())
        d = json.load(_gh_oneshot(req))
        tag = str(d.get("tag_name") or "").lstrip("Mm")  # M158... -> 158...
        ver, url, name = None, None, None
        for a in (d.get("assets") or []):
            n = a.get("name") or ""
            # plain arm64 .deb: thorium-browser_<ver>_arm64.deb
            if (n.startswith("thorium-browser_") and n.endswith("_arm64.deb")
                    and "_AVX" not in n and "_SSE" not in n):
                ver, url, name = tag, a.get("browser_download_url"), n
                break
        _gh_ok()
        _THORIUM_CACHE.update(ver=ver, url=url, name=name, ts=now)  # cache success only
    except Exception as e:  # noqa: BLE001
        _gh_fail()
        _browser_line("thorium check failed: %r" % (e,))
    return _THORIUM_CACHE["ver"], _THORIUM_CACHE["url"], _THORIUM_CACHE["name"]


def browser_check():
    """Check whether a newer Thorium release exists than is installed. Populates
    the shared state and returns {available, installed, latest}. Safe to call on
    every status poll (GitHub result is cached)."""
    inst = thorium_installed_version()
    ver, url, name = thorium_latest()
    avail = bool(inst and ver and _thorium_ver_key(ver) > _thorium_ver_key(inst))
    with _BROWSER_UPD["lock"]:
        _BROWSER_UPD.update(installed=inst, latest=ver, available=avail)
    return {"available": avail, "installed": inst, "latest": ver}


def _dl_progress(url, dest):
    """Download url -> dest in chunks, reporting progress into the browser log.
    Returns True when a non-empty file landed."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "kiosk-admin",
            "Referer": "https://github.com/",
        })
        total = 0
        with urllib.request.urlopen(req, timeout=30) as r:
            cl = r.headers.get("Content-Length")
            if cl and cl.isdigit():
                total = int(cl)
            downloaded = 0
            prev = -1
            with open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = int(downloaded / total * 100)
                        if pct - prev >= 2:
                            _set_browser_pct(pct, "Downloading Thorium\u2026")
                            prev = pct
        return os.path.getsize(dest) > 0
    except Exception as e:  # noqa: BLE001
        _browser_line("download error: %r" % (e,))
        return False


def _stream_apt(cmd):
    """Run an apt command in the foreground, streaming output to the browser log
    and deriving a percentage from any 'NN%' apt prints. Returns the exit code."""
    _browser_line("$ " + " ".join(cmd))
    rc = -1
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in p.stdout:
            l = line.rstrip("\n")
            _browser_line(l)
            m = re.search(r"(\d{1,3})\s*%", l)
            if m:
                _set_browser_pct(int(m.group(1)), "Installing Thorium\u2026")
        rc = p.wait()
    except Exception as e:  # noqa: BLE001
        _browser_line("error: %r" % (e,))
    return rc


def browser_install():
    """Download + install the latest arm64 Thorium .deb and restart the kiosk
    browser so the new binary is used. Reuses apt for the install (deps resolve
    from repos) and streams progress into the Updates tab. Never raises."""
    # Force a real check: bypass the cache and any recent-failure marker so an
    # explicit user 'Update' always tries, even right after a transient blip.
    _THORIUM_CACHE["ts"] = 0
    _GH_ERR["t"] = 0
    with _BROWSER_UPD["lock"]:
        _BROWSER_UPD.update(state="running", current="install", pct=0, phase="Checking")
    try:
        inst = thorium_installed_version()
        ver, url, name = thorium_latest()
        with _BROWSER_UPD["lock"]:
            _BROWSER_UPD["installed"] = inst
            _BROWSER_UPD["latest"] = ver
        if not inst:
            _browser_line("Thorium is not installed on this device (Chromium is in use). Nothing to update.")
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="done", current=None, phase="")
            return
        if not ver or not url:
            _browser_line("Could not reach GitHub to check for a new Thorium version.")
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="done", current=None, phase="")
            return
        if _thorium_ver_key(ver) <= _thorium_ver_key(inst):
            _browser_line("Thorium is up to date (%s)." % inst)
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="done", current=None, phase="")
            return
        _browser_line("New Thorium version available: %s  ->  %s" % (inst, ver))
        _browser_line("Installing from %s" % name)
        tmp = "/tmp/thorium-arm64-latest.deb"
        if not _dl_progress(url, tmp):
            _browser_line("Download failed -- Thorium was not updated.")
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="error", current=None, phase="", pct=0)
            return
        rc = _stream_apt([
            "env", "DEBIAN_FRONTEND=noninteractive",
            "apt-get", "install", "-y", tmp,
        ])
        newv = thorium_installed_version()
        if rc == 0 and newv:
            _browser_line("Thorium updated %s -> %s" % (inst, newv))
            _browser_line("Restarting kiosk browser to apply the update \u2026")
            # Kill only the --kiosk browser; the LightDM session loop relaunches
            # it with the freshly installed binary. Match thorium too, not just
            # chromium (Thromium's process name is 'thorium').
            run(["pkill", "-f", "(chromium|thorium).*--kiosk"])
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="done", current=None, phase="", pct=100)
        else:
            _browser_line("Install exited %d -- Thorium may not have updated." % rc)
            with _BROWSER_UPD["lock"]:
                _BROWSER_UPD.update(state="error" if rc != 0 else "done",
                                    current=None, phase="", pct=0)
    except Exception as e:  # noqa: BLE001
        _browser_line("error: %r" % (e,))
        with _BROWSER_UPD["lock"]:
            _BROWSER_UPD.update(state="error", current=None, phase="", pct=0)


def _su_line(line):
    with _SELFUPDATE["lock"]:
        _SELFUPDATE["log"].append(str(line))


def _norm_ver(v):
    """'v2.0.0-rc1' -> (2, 0, 0). Leading 'v'/non-digits tolerated."""
    m = re.match(r"v?(\d+(?:\.\d+)*)", str(v or ""))
    if not m:
        return (0,)
    parts = tuple(int(x) for x in m.group(1).split("."))
    return parts + (0,) * (3 - len(parts))


def selfupdate_installed_version():
    try:
        cfg = load_config()
        return str(((cfg.get("system") or {}).get("version")) or _DEFAULT_VERSION)
    except Exception:  # noqa: BLE001
        return _DEFAULT_VERSION


# Self-update channel. 'stable' is version-gated (only updates when the project's
# declared version advances) so an uncommitted main change never breaks a working
# kiosk; 'beta' applies every commit ahead of the installed build. Both pull from
# the same branch -- they differ only in *when* an update is offered.
_SU_CHANNEL_LABELS = {
    "stable": ("Stable", "Updates only when a new version is published"),
    "beta": ("Beta", "Every commit on main \u2014 bleeding edge"),
}


def _su_channel():
    """Current self-update channel from config: 'stable' or 'beta'. Defaults to
    'beta' so a fresh install applies every commit on main (bleeding edge) -- the
    operator develops on main and wants their devices to track it. Keep 'stable'
    in config.json (or set it via the GUI) for a version-gated, release-only device."""
    try:
        cfg = load_config()
        ch = str((cfg.get("selfupdate") or {}).get("channel") or "").strip().lower()
        if ch in ("stable", "beta"):
            return ch
    except Exception:  # noqa: BLE001
        pass
    return "beta"


def _su_channel_info():
    ch = _su_channel()
    label, desc = _SU_CHANNEL_LABELS.get(ch, _SU_CHANNEL_LABELS["stable"])
    return {"channel": ch, "label": label, "description": desc}


def device_commit_hash():
    """Short commit hash of the build currently on this device (the COMMIT file
    written at deploy time, refreshed by a self-update). None if absent."""
    try:
        with open(os.path.join(WEB_ROOT, "COMMIT")) as f:
            return (f.read().strip() or None)
    except Exception:  # noqa: BLE001
        return None


def github_latest():
    """Latest release (tag + changelog) from GitHub, cached ~2 min. Returns
    (tag_name_or_None, body_or_None). Never raises -- offline = no update."""
    now = time.time()
    if _GH_CACHE["ts"] and now - _GH_CACHE["ts"] < GH_TTL:
        return _GH_CACHE["tag"], _GH_CACHE["body"]
    tag, body = None, ""
    try:
        req = urllib.request.Request(
            GITHUB_API + "/releases/latest",
            headers=_gh_headers())
        d = json.load(_gh_oneshot(req))
        tag = d.get("tag_name")
        body = d.get("body") or ""
        _GH_CACHE.update(tag=tag, body=body, ts=now)   # cache success only
        _gh_ok()
    except Exception as e:  # noqa: BLE001
        _gh_fail()
        _su_line(f"github unreachable: {e!r}")
    return tag, body


def github_latest_version():
    """Current version string from the repo About page version pill
    (id='abt-version' -> 'Version X.Y.Z'), cached ~2 min. This is a version
    signal that does NOT depend on a formal GitHub Release, so commit-based
    updates still report the right number. Returns None when offline."""
    now = time.time()
    if _GH_CACHE["ts"] and now - _GH_CACHE["ts"] < GH_TTL:
        return _GH_CACHE.get("ver")
    ver = None
    try:
        req = urllib.request.Request(
            GITHUB_RAW_BASE + "/rootfs/usr/local/share/kiosk/about.html",
            headers=_gh_headers())
        text = _gh_oneshot(req).read().decode("utf-8", "replace")
        m = re.search(r'id="abt-version">Version\s+([0-9][0-9.]*)', text)
        if m:
            ver = m.group(1).strip()
        _GH_CACHE.update(ver=ver, ts=now)   # cache success only (even ver=None)
        _gh_ok()
    except Exception as e:  # noqa: BLE001
        _gh_fail()
        log(f"version fetch failed: {e!r}")
    return ver


def github_commits(limit=12):
    """Recent commits from the repo branch self-update pulls from, cached ~2 min.
    Returns a list of {sha, url, message, date}. Never raises -- offline = []."""
    now = time.time()
    if _GH_CACHE["ts"] and now - _GH_CACHE["ts"] < GH_TTL and _GH_CACHE.get("commits"):
        return _GH_CACHE["commits"]
    out = []
    try:
        req = urllib.request.Request(
            GITHUB_API + "/commits?per_page=%d" % min(int(limit), 50),
            headers=_gh_headers())
        data = json.load(_gh_oneshot(req))
        for c in (data or []):
            cm = c.get("commit") or {}
            au = cm.get("author") or {}
            full = c.get("sha") or ""
            out.append({
                # short sha keeps prefix-matching against the on-device COMMIT
                # marker working; full_sha exposes the complete id for the UI.
                "sha": full[:7],
                "full_sha": full,
                "url": c.get("html_url")
                       or GITHUB_API.replace("api.github.com/repos/", "github.com/") + "/commit/" + full,
                "message": ((cm.get("message") or "").splitlines() or [""])[0].strip(),
                "date": (au.get("date") or ""),
                "author": ((au.get("name") or "").strip() or None),
            })
        _GH_CACHE["commits"] = out   # cache success only
        _gh_ok()
    except Exception as e:  # noqa: BLE001
        _gh_fail()
        log(f"commits fetch failed: {e!r}")
    return out


def github_head(force=False):
    """Short sha of HEAD on the update branch. Cached ~2 min so repeated GUI
    status polls don't burn GitHub's unauthenticated 60/hr rate limit (which
    otherwise returns empty and reads as 'no updates'). Never raises -- offline
    -> ''. When ``force`` is set the cache is skipped so a commit pushed moments
    ago is detected immediately instead of reading as 'up to date' behind the
    stale-cache window."""
    now = time.time()
    if not force and _GH_CACHE["head_ts"] and now - _GH_CACHE["head_ts"] < GH_TTL:
        return _GH_CACHE["head"] or ""
    sha = ""
    try:
        req = urllib.request.Request(GITHUB_API + "/commits?per_page=1",
            headers=_gh_headers())
        data = json.load(_gh_oneshot(req))
        if data:
            sha = (data[0].get("sha") or "")[:7]
            _GH_CACHE["head"] = sha
            _GH_CACHE["head_ts"] = now
            # keep the cached commit list fresh: a new HEAD invalidates it so
            # commits_ahead() walks current history instead of a stale one
            _GH_CACHE["commits"] = None
            _gh_ok()
            return sha
    except Exception as e:  # noqa: BLE001
        _gh_fail()
        log(f"head fetch failed: {e!r}")
    return ""


def commits_ahead(installed_sha, limit=50):
    """Commits on the update branch newer than installed_sha, newest-first.
    Walks from HEAD down and stops once installed_sha is reached. Returns []
    when up to date or offline -- so every commit becomes an incremental
    update the end user can pull."""
    latest = github_head()
    if not latest:
        return []
    if installed_sha and installed_sha == latest:
        return []
    ahead = []
    for c in github_commits(limit):
        # match on prefix so differing short-hash lengths still line up
        if installed_sha and (c["sha"] == installed_sha or c["sha"].startswith(installed_sha) or installed_sha.startswith(c["sha"])):
            break
        ahead.append(c)
    return ahead[:limit]


def gh_raw_fingerprint(rel_path):
    """Byte size of a repo file as served from GitHub raw, cached per HEAD so
    repeated GUI status polls make only one real fetch per new commit (raw
    githubusercontent.com has its own generous anonymous budget). Returns None
    when unreachable -- callers must treat None as 'unknown', never 'in sync'."""
    head = _GH_CACHE.get("head") or github_head()
    cache = _GH_CACHE.setdefault("raw", {})
    entry = cache.get(rel_path)
    if entry and entry[1] == head:
        return entry[0]
    try:
        req = urllib.request.Request(
            f"{GITHUB_RAW_BASE}/{rel_path}", headers=_gh_headers())
        with urllib.request.urlopen(req, timeout=20) as resp:
            size = int(resp.headers.get("Content-Length") or 0)
        cache[rel_path] = (size, head)
        return size
    except Exception:  # noqa: BLE001 - offline / rate-limit -> unknown
        return None


def content_drift():
    """Destinations whose on-disk size no longer matches GitHub. Used to heal a
    device whose commit marker already equals HEAD but whose files drifted (a
    partial self-update, a manual edit, or corruption): the normal commit check
    would report 'up to date' and never restore them."""
    drifted = []
    for rel, dest in SU_FILES:
        gh_size = gh_raw_fingerprint(rel)
        if gh_size is None:
            continue  # offline -> skip, never a false positive
        if not os.path.isfile(dest):
            # A file that exists on GitHub but is missing locally (a partial
            # self-update, manual deletion, or corruption) must be restored.
            # Flag it so self-update restores it instead of bailing 'nothing to update'.
            drifted.append(dest)
            continue
        try:
            local_size = os.path.getsize(dest)
        except OSError:
            continue
        if local_size != gh_size:
            drifted.append(dest)
    return drifted


def selfupdate_check():
    from datetime import datetime, timezone
    with _SELFUPDATE["lock"]:
        _SELFUPDATE["last_check"] = datetime.now(timezone.utc).isoformat()
    installed = selfupdate_installed_version()
    _su_line("=== Checking GitHub ===")
    installed_commit = device_commit_hash()
    with _SELFUPDATE["lock"]:
        _SELFUPDATE.update(stage="Checking GitHub…")
    tag, body = github_latest()
    latest = re.sub(r"^v", "", str(tag or ""))
    # version from the About page pill — a signal that does NOT depend on a
    # formal GitHub Release, so commit-based updates still report correctly
    parsed_ver = github_latest_version()
    if parsed_ver and _norm_ver(parsed_ver) > _norm_ver(latest or "0"):
        latest = parsed_ver
    # Force a fresh HEAD on an explicit check so a commit pushed moments ago is
    # detected right away instead of being hidden by the ~15 min cache (which
    # otherwise reads as 'no updates' right after a push). commits_ahead() then
    # walks the freshly cached history.
    github_head(force=True)
    ahead = commits_ahead(installed_commit)
    commit_avail = bool(ahead)
    # Stable channel is version-gated: only surface normal updates when the
    # project's declared version (about.html pill) has advanced past the build
    # currently installed, so uncommitted main churn never breaks a working
    # kiosk. Content-drift self-heal below still runs regardless of channel.
    if _su_channel() == "stable" and parsed_ver:
        if not (_norm_ver(parsed_ver) > _norm_ver(installed or "0")):
            commit_avail = False
            ahead = []
    release_avail = bool(latest) and _norm_ver(latest) > _norm_ver(installed or "0")
    # Self-heal: if the commit marker already equals HEAD but on-disk files
    # differ from GitHub (a partial self-update, a manual edit, or corruption),
    # a normal check would report 'up to date' and never restore them. Surface
    # it as an update so the user can run it and get back to a known-good build.
    drift = content_drift()
    if drift and not (commit_avail or release_avail):
        ahead = [{
            "sha": "drift",
            "full_sha": "content-drift",
            "message": "Local kiosk files are out of sync with GitHub \u2014 run Update to restore them",
            "url": "#",
            "author": "kiosk",
            "date": time.strftime("%Y-%m-%d"),
        }]
        commit_avail = True
    avail = commit_avail or release_avail
    # changelog: list the pending commits (each is an incremental update);
    # fall back to the release body when there are no commits ahead.
    if commit_avail:
        cl_lines = []
        for c in ahead[:12]:
            cl_lines.append("%s  %s" % (c["sha"], c["message"]))
        changelog = "\n".join(cl_lines)
    else:
        changelog = body or ""
    unreachable = _gh_recently_failed()
    rate_limited = _gh_recently_ratelimited()
    with _SELFUPDATE["lock"]:
        _SELFUPDATE.update(installed_version=installed,
                           latest_version=latest,
                           installed_commit=installed_commit,
                           commits_ahead=ahead[:12],
                           changelog=changelog,
                           content_drift=drift or [],
                           state="done", current=None, stage=None,
            notice=(rate_limited or unreachable) and (
                "GitHub check rate limit hit (anonymous 60/hour) - checks may be slow or stale. Add a token to raise the limit."
                if rate_limited else "GitHub not reachable right now"),
            rate_limited=rate_limited)
    head = github_head()
    if rate_limited or unreachable:
        _SELFUPDATE["state"] = "unreachable"
        verdict = "UNREACHABLE \u2014 GitHub not reachable right now"
    elif commit_avail:
        verdict = "UPDATE AVAILABLE (%d commit(s))" % len(ahead)
    elif release_avail:
        verdict = "UPDATE AVAILABLE -> %s" % latest
    else:
        verdict = "up to date"
    _su_line("installed %s (%s)  HEAD %s  ->  %s" % (
        installed or "?", installed_commit or "unknown", head or "unknown", verdict))
    return {"installed": installed, "latest": latest,
            "available": avail, "unreachable": unreachable,
            "rate_limited": rate_limited}


_LAUNCHER_BASENAMES = frozenset({
    # These are deployed by self-update, which downloads them from
    # raw.githubusercontent.com (always 0644) and swaps them in via os.replace()
    # WITHOUT chmod. A stripped kiosk-launch.sh makes LightDM's session fail
    # silently -- black screen, no browser. We re-assert the exec bit at startup
    # and after every update so this self-heals even if a future deploy strips it.
    "kiosk-launch.sh",
    "kiosk-session.sh",
    "kiosk-idle.py",
    "kiosk-scheduler.py",
    "kiosk-admin.py",
})


def ensure_launcher_exec_bits():
    """Re-assert the executable bit on the kiosk launcher scripts (best effort)."""
    bin_dir = "/usr/local/bin"
    for name in _LAUNCHER_BASENAMES:
        path = os.path.join(bin_dir, name)
        try:
            if os.path.isfile(path):
                mode = os.stat(path).st_mode
                if not (mode & 0o111):
                    os.chmod(path, mode | 0o755)
        except OSError:  # noqa: BLE001 -- never block startup / an update
            pass


def selfupdate_apply():
    """Download the latest branch files, verify + back up + atomically swap
    each, syntax-check the new kiosk-admin.py before committing, then restart.
    Applies commits ahead of the installed build (not just formal releases).
    Any failure leaves the previous files intact (best-effort rollback)."""
    _su_line("=== Kiosk update from GitHub started ===")
    # Bail out early if GitHub has been unreachable just now, so we don't start a
    # doomed download that half-applies and rolls back (wasteful + confusing).
    if _gh_recently_failed():
        _su_line("GitHub recently unreachable -- aborting until it recovers")
        with _SELFUPDATE["lock"]:
            _SELFUPDATE.update(state="error", current="update")
        return
    installed_version = selfupdate_installed_version()
    installed_commit = device_commit_hash()
    tag, body = github_latest()
    latest = re.sub(r"^v", "", str(tag or ""))
    # Fresh HEAD so an explicit Update won't bail on a stale 'already latest'.
    latest_commit = github_head(force=True)
    if not latest_commit:
        _su_line("GitHub unreachable -- nothing to update")
        with _SELFUPDATE["lock"]:
            _SELFUPDATE.update(state="error", current="update")
        return
    release_avail = bool(latest) and _norm_ver(latest) > _norm_ver(installed_version or "0")
    # Self-heal: even when the commit marker already equals HEAD, restore files
    # if they have drifted from GitHub (partial update / corruption / manual
    # edit). Otherwise this early-return would leave a stale body in place and
    # the drift reported by selfupdate_check() could never be applied.
    drift = content_drift()
    # Stable channel is version-gated: only apply when the project's declared
    # version (about.html pill) has advanced past the installed build, so an
    # uncommitted main change never rewrites a working kiosk. Drift self-heal
    # above still runs regardless of channel.
    if _su_channel() == "stable" and not drift:
        pill = github_latest_version() or ""
        if pill and not (_norm_ver(pill) > _norm_ver(installed_version or "0")):
            _su_line("stable channel -- no new version (on %s) -- nothing to update" % installed_version)
            with _SELFUPDATE["lock"]:
                _SELFUPDATE.update(state="done", current="update", stage=None)
            return
    if installed_commit == latest_commit and not release_avail and not drift:
        _su_line("already on the latest commit (%s) -- nothing to update" % latest_commit)
        with _SELFUPDATE["lock"]:
            _SELFUPDATE.update(state="done", current="update", stage=None)
        return
    if drift:
        _su_line("content drift detected -- restoring files from GitHub")
    ts = int(time.time())
    tmpdir = f"/tmp/kiosk-su-{ts}"
    try:
        os.makedirs(tmpdir, exist_ok=True)
    except OSError:
        pass
    applied = []
    n_files = len(SU_FILES)
    with _SELFUPDATE["lock"]:
        _SELFUPDATE.update(stage="Downloading files", progress=[0, n_files])
    try:
        for i, (rel, dest) in enumerate(SU_FILES):
            url = f"{GITHUB_RAW_BASE}/{rel}"
            _su_line(f"downloading {os.path.basename(dest)} \u2026")
            try:
                req = urllib.request.Request(
                    url, headers=_gh_headers())
                data = urllib.request.urlopen(req, timeout=30).read()
            except Exception as e:  # noqa: BLE001
                _su_line(f"  download failed: {e!r}")
                raise
            if not data or len(data) < 64:
                _su_line(f"  skipping empty/small ({len(data)} B)")
                continue
            newp = dest + ".new"
            # Create parent dirs so nested SU_FILES paths (e.g. an extension
            # folder) deploy cleanly even if the directory does not exist yet.
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
            except OSError:
                pass
            with open(newp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            # syntax-check python before committing it into place
            if dest.endswith(".py"):
                with _SELFUPDATE["lock"]:
                    _SELFUPDATE.update(stage="Verifying " + os.path.basename(dest))
                _su_line("  syntax-checking kiosk-admin.py \u2026")
                chk = os.path.join(tmpdir, "kiosk-admin.check.py")
                shutil.copy2(newp, chk)
                rc = subprocess.call(["python3", "-m", "py_compile", chk])
                if rc != 0:
                    _su_line("  !! new kiosk-admin.py fails py_compile \u2014 aborting")
                    try:
                        os.remove(newp)
                    except OSError:
                        pass
                    raise RuntimeError("new kiosk-admin.py failed syntax check")
            with _SELFUPDATE["lock"]:
                _SELFUPDATE.update(stage="Downloading files")
            # backup existing, then atomic replace
            if os.path.isfile(dest):
                bk = f"{dest}.bak.{ts}"
                shutil.copy2(dest, bk)
                _su_line(f"  backed up -> {os.path.basename(bk)}")
            os.replace(newp, dest)
            applied.append(os.path.basename(dest))
            with _SELFUPDATE["lock"]:
                _SELFUPDATE.update(progress=[i + 1, n_files])
            _su_line(f"  installed {os.path.basename(dest)} ({len(data)} B)")
        # reflect the new version in config (preserve all other settings).
        # Prefer the version parsed from the About page so commit-based updates
        # report correctly; fall back to the release tag otherwise.
        parsed_ver = github_latest_version()
        target_ver = parsed_ver or latest
        try:
            cfg = load_config()
            syssec = cfg.setdefault("system", {})
            cur = syssec.get("version") or _DEFAULT_VERSION
            if target_ver and _norm_ver(target_ver) > _norm_ver(cur):
                syssec["version"] = target_ver
                save_config(cfg)
                _su_line(f"config version -> {target_ver}")
            elif latest and syssec.get("version") != latest:
                syssec["version"] = latest
                save_config(cfg)
                _su_line(f"config version -> {latest}")
        except Exception as e:  # noqa: BLE001
            _su_line(f"note: could not bump config version: {e!r}")
        # refresh the on-device commit marker so subsequent checks detect the new
        # HEAD (and login/status show the right installed commit)
        try:
            with open(os.path.join(WEB_ROOT, "COMMIT"), "w") as f:
                f.write(latest_commit + "\n")
            _su_line(f"commit marker -> {latest_commit}")
        except Exception as e:  # noqa: BLE001
            _su_line(f"note: could not write COMMIT marker: {e!r}")
        # Self-heal exec bits: raw.githubusercontent serves these as 0644, so the
        # freshly swapped-in kiosk-launch.sh would otherwise be non-executable.
        ensure_launcher_exec_bits()
        # Ensure RAM-backed dirs from tmpfiles.d drop-ins exist now (not just at the
        # next boot) so a self-update without reboot can't leave Chromium unable to
        # find /run/chromium-profile. Runs as root; no-op if the drop-in is absent.
        try:
            subprocess.call(["systemd-tmpfiles", "--create",
                             "/etc/tmpfiles.d/chromium-kiosk.conf"])
        except Exception:  # noqa: BLE001
            pass
        with _SELFUPDATE["lock"]:
            _SELFUPDATE.update(progress=[n_files, n_files],
                               installed_version=target_ver or None,
                               installed_commit=latest_commit,
                               stage="Restarting services…")
        _su_line(f"=== applied {len(applied)} file(s) \u2014 restarting kiosk services \u2026")
        # Remove the obsolete boot-speedup drop-in dir, superseded by full-unit
        # shadows (drop-ins cannot remove dependencies on current systemd).
        shutil.rmtree("/etc/systemd/system/systemd-user-sessions.service.d",
                      ignore_errors=True)
        # Pick up any new/changed systemd units or drop-ins shipped by this
        # update so they apply immediately instead of waiting for the next reboot.
        try:
            subprocess.call(["systemctl", "daemon-reload"])
        except Exception:  # noqa: BLE001
            pass
        # Restart the admin panel first, then the scheduler daemon so it loads
        # any new code. The scheduler re-reads config.json every tick, so schedule
        # changes take effect within ~15s even without a restart.
        my_pid = os.getpid()
        subprocess.call(["systemctl", "restart", "kiosk-admin"])
        subprocess.call(["systemctl", "restart", "kiosk-scheduler"])
        # Always move the UI out of the "running" state so it never hangs at
        # 100%. If this process is still alive, systemd did not restart it (e.g.
        # a manual/non-systemd launch): files are written to disk and take effect
        # on the next start or page reload. On real hardware systemd kills and
        # relaunches us here, so this branch only matters when we survive.
        try:
            os.kill(my_pid, 0)
            # Drop the stale ahead/changelog cache so status recomputes from the
            # fresh marker (installed == HEAD -> no commits ahead). Otherwise the
            # just-installed commit keeps showing as pending "will be installed".
            _SELFUPDATE.update(state="done", current=None, stage=None,
                               commits_ahead=None, changelog=None)
            _su_line("=== update complete — applied to disk; not restarted by systemd, reload the page to load new code ===")
        except OSError:
            _SELFUPDATE.update(state="done", current=None, stage=None,
                               commits_ahead=None, changelog=None)
            _su_line("=== update complete — services restarted ===")
    except Exception as e:  # noqa: BLE001
        _su_line(f"ERROR \u2014 previous versions retained: {e!r}")
        for _, dest in SU_FILES:
            p = dest + ".new"
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        with _SELFUPDATE["lock"]:
            _SELFUPDATE.update(state="error", current="update")


def log(msg):
    print(f"[kiosk-admin] {msg}", flush=True)


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)

# Where Chromium applies the page-override stylesheet (mirrors kiosk-launch.sh).
PAGE_CSS_PATH = "/usr/local/share/kiosk/custom.css"


def _write_page_css(cfg=None):
    """Sync config's kiosk.page_css into the Chromium user-stylesheet file.

    The admin runs as root, so this always succeeds even though the autologin
    users cannot write /usr/local/share/kiosk/. kiosk-launch.sh only regenerates
    this file on a browser relaunch (and can miss it), so we keep it in sync here
    whenever config changes or the admin restarts the browser. Best-effort: a CSS
    sync failure must never break a config save or a restart.
    """
    try:
        if cfg is None:
            try:
                cfg = load_config()
            except Exception:  # noqa: BLE001
                return False
        k = cfg.get("kiosk") or {}
        page_css = str(k.get("page_css") or "").strip()
        if not (k.get("page_css_enabled", False) and page_css):
            return False
        os.makedirs(os.path.dirname(PAGE_CSS_PATH), exist_ok=True)
        tmp = PAGE_CSS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(page_css)
        os.replace(tmp, PAGE_CSS_PATH)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"page-css sync skipped: {e!r}")
        return False


# Keys that must never be serialized into a downloaded config export. The GitHub
# self-update token lives in /etc/kiosk/github_token (never in config.json), but
# this is defense-in-depth: strip any stray secret so an exported config can't
# leak it.
_SECRET_KEYS = {"github_token", "password_hash", "salt"}


def _redact_secrets(obj):
    if isinstance(obj, dict):
        return {k: (_redact_secrets(v) if k not in _SECRET_KEYS else None)
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_secrets(i) for i in obj]
    return obj


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                               PBKDF2_ITERATIONS).hex()


def check_password(cfg, password):
    auth = cfg.get("auth", {})
    expected = auth.get("password_hash", "")
    salt = auth.get("salt", "")
    if not expected or not salt:
        return False
    actual = hash_password(password, salt)
    return hmac.compare_digest(actual, expected)


def run(cmd, **kw):
    """Run a command, return (rc, stdout+stderr). Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=kw.pop("timeout", 60), **kw)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


_X_ENV_CACHE = None


def x_env():
    """Environment for talking to the kiosk's X server.

    The autologin account is configurable (install-kiosk.sh KIOSK_USER), so
    read it from the LightDM config instead of hardcoding a home directory —
    xrandr/xset/scrot keep working no matter which user runs the session.
    """
    global _X_ENV_CACHE
    if _X_ENV_CACHE is None:
        user = "kiosk-auto"
        try:
            with open("/etc/lightdm/lightdm.conf.d/10-kiosk.conf") as f:
                for line in f:
                    if line.startswith("autologin-user="):
                        user = line.split("=", 1)[1].strip() or user
                        break
        except OSError:
            pass
        _X_ENV_CACHE = dict(os.environ, DISPLAY=":0",
                            XAUTHORITY=f"/home/{user}/.Xauthority")
    return _X_ENV_CACHE


ROT_NAMES = {0: "normal", 90: "right", 180: "inverted", 270: "left"}


def parse_xrandr(query_out):
    """Parse `xrandr --query` output into per-output info.

    Returns {name: {"connected": bool, "current": [w, h] | None,
                    "modes": [{"mode", "preferred", "rates": [...]}, ...]}}
    """
    outputs = {}
    current = None
    for line in query_out.splitlines():
        m = re.match(r"^\s*(\S+)\s+(connected|disconnected)", line)
        if m:
            name, state = m.group(1), m.group(2)
            info = {"connected": state == "connected", "current": None,
                    "modes": []}
            cm = re.search(r"(\d+)x(\d+)\+(\d+)\+(\d+)", line)
            if cm:
                info["current"] = [int(cm.group(1)), int(cm.group(2))]
            outputs[name] = info
            current = name
            continue
        if current is None or not outputs[current]["connected"]:
            continue
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        mode_name, rest = parts[0], parts[1]
        rates = [float(x) for x in re.findall(r"\d+\.\d+", rest)]
        if not rates:
            continue
        outputs[current]["modes"].append({
            "mode": mode_name,
            "preferred": "*" in rest,
            "rates": sorted(set(rates), reverse=True),
        })
    return outputs


def xrandr_apply(display_cfg):
    """Apply per-output display settings on the live X session (best effort).

    Accepts {"outputs": {name: {enabled, resolution, refresh_rate,
    rotation, pos}}, ...}. Falls back to the legacy single-display fields for
    the first connected output when no outputs map is present. Enabled
    outputs without an explicit [x, y] position are laid out left-to-right.
    """
    env = x_env()
    rc, out = run(["xrandr", "--query"], env=env)
    if rc != 0:
        return False, "no active X session (display apply skipped)"
    outputs = parse_xrandr(out)
    connected = [n for n in outputs if outputs[n]["connected"]]
    if not connected:
        return False, "no connected display found"

    cfg_outputs = display_cfg.get("outputs")
    if not isinstance(cfg_outputs, dict) or not cfg_outputs:
        # legacy single-display config -> apply to first connected output
        cfg_outputs = {connected[0]: {
            "enabled": True,
            "resolution": display_cfg.get("resolution", "1920x1080"),
            "refresh_rate": display_cfg.get("refresh_rate", 60),
            "rotation": display_cfg.get("rotation", 0),
        }}

    # config order first (stable layout), then any unconfigured outputs
    ordered = [n for n in cfg_outputs if n in connected] + \
              [n for n in connected if n not in cfg_outputs]

    cmd = ["xrandr"]
    cursor_x = 0
    for name in ordered:
        o = cfg_outputs.get(name) or {}
        if not bool(o.get("enabled", True)):
            cmd += ["--output", name, "--off"]
            continue
        res = str(o.get("resolution") or "1920x1080")
        rate = int(o.get("refresh_rate") or 60)
        rot = ROT_NAMES.get(int(o.get("rotation") or 0), "normal")
        pos = o.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            cmd += ["--output", name, "--mode", res, "--rate", str(rate),
                    "--rotate", rot,
                    "--pos", f"{int(pos[0])}x{int(pos[1])}"]
        else:
            cmd += ["--output", name, "--mode", res, "--rate", str(rate),
                    "--rotate", rot]
            try:
                w, h = (int(v) for v in res.split("x"))
            except ValueError:
                w = h = 0
            cursor_x += h if int(o.get("rotation") or 0) % 180 else w
    rc, out = run(cmd, env=env)
    return rc == 0, out.strip()


# ---------------------------------------------------------------------------
# Minimal RFC6455 WebSocket support (stdlib only) for /ws/terminal
# ---------------------------------------------------------------------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def ws_read_frame(sock):
    """Read one client frame. Returns (opcode, payload); (None, None) on EOF."""
    header = _recv_exact(sock, 2)
    if header is None:
        return None, None
    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None, None
        length = int.from_bytes(ext, "big")
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None, None
        length = int.from_bytes(ext, "big")
    if length > (1 << 20):  # sanity cap for a terminal stream
        raise ConnectionError("frame too large")
    mask = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None, None
    if masked and payload:
        payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    return opcode, payload


def ws_write_frame(sock, data, opcode=0x1):
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(data)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header += n.to_bytes(2, "big")
    else:
        header.append(127)
        header += n.to_bytes(8, "big")
    sock.sendall(bytes(header) + data)


def ws_handshake(handler):
    """Validate the upgrade request and send 101. True on success."""
    key = handler.headers.get("Sec-WebSocket-Key", "")
    if not key or "websocket" not in (handler.headers.get("Upgrade") or "").lower():
        return False
    accept = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    body = ("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
    handler.wfile.write(body)
    handler.wfile.flush()
    return True


_BROWSER_PGREP = "(chromium|thorium).*--kiosk"


def _kv(line):
    """Parse a `systemctl show` key=value line into (key, value)."""
    if "=" not in line:
        return None, None
    k, v = line.split("=", 1)
    v = v.strip()
    if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
        v = v[1:-1]
    return k, v


def _unit_show(unit):
    """Return {key: value} for the fields we care about, or {} if unknown."""
    # systemctl takes ONE property per -p flag; passing several after a single
    # -p makes it treat the rest as extra unit names (all reported not-found),
    # which is what made every service read missing. Emit one -p per property.
    props = ["LoadState", "ActiveState", "SubState", "MainPID", "ActiveEnterTimestamp",
             "NRestarts"]
    rc, out = run(["systemctl", "show", unit] + [tok for p in props for tok in ("-p", p)])
    if rc != 0:
        return {}
    d = {}
    for line in out.splitlines():
        k, v = _kv(line)
        if k is not None:
            d[k] = v
    return d


def _clk():
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except Exception:  # noqa: BLE001
        return 100.0


def _fmt_dur(seconds):
    """Human-readable age, e.g. '2d 3h 4m' (drops leading zero groups)."""
    if not seconds or seconds <= 0:
        return "\u2014"
    d = int(seconds // 86400); seconds -= d * 86400
    h = int(seconds // 3600); seconds -= h * 3600
    m = int(seconds // 60); s = int(seconds % 60)
    parts = []
    if d:
        parts.append("%dd" % d)
    if h:
        parts.append("%dh" % h)
    if m:
        parts.append("%dm" % m)
    parts.append("%ds" % s)
    return " ".join(parts[:3])


def _since(ts):
    """Age of a systemd ActiveEnterTimestamp string -> human duration."""
    if not ts:
        return "\u2014"
    from datetime import datetime
    # systemd prints e.g. 'Fri 04 Dec 2026 08:15:30 +0100' (day-month-year,
    # not ISO). Match that, with/without nanoseconds and timezone.
    fmts = ["%a %d %b %Y %H:%M:%S.%f %z", "%a %d %b %Y %H:%M:%S %z",
            "%a %d %b %Y %H:%M:%S"]
    t = None
    for f in fmts:
        try:
            t = datetime.strptime(ts, f)
            break
        except ValueError:
            continue
    if t is None:
        return "\u2014"
    return _fmt_dur((datetime.now(t.tzinfo) - t).total_seconds())


def _pid_stats(pids, clk, interval=1.0):
    """Live CPU% and current RSS (MB) for the given pids via a ~interval delta."""
    if not pids:
        return {}
    clk = clk or 100.0

    def read_stat(pid):
        try:
            with open("/proc/%d/stat" % pid) as f:
                data = f.read()
                rp = data.rfind(")")          # comm may hold spaces/parens
                fields = data[rp + 2:].split()
                utime = int(fields[11])        # after state (index 0)
                stime = int(fields[12])
            rss = 0
            with open("/proc/%d/status" % pid) as f:
                for ln in f:
                    if ln.startswith("VmRSS:"):
                        rss = int(ln.split()[1]) * 1024   # kB -> bytes
                        break
            return utime + stime, rss
        except Exception:  # noqa: BLE001
            return None, None

    t0 = time.monotonic()
    s1 = {p: read_stat(p) for p in pids}
    time.sleep(interval)
    s2 = {p: read_stat(p) for p in pids}
    wall = max(0.05, time.monotonic() - t0)
    out = {}
    for p in pids:
        u1, r1 = s1.get(p, (None, None))
        u2, r2 = s2.get(p, (None, None))
        if u1 is None or u2 is None:
            continue                       # too short-lived / gone this cycle
        cpu = max(0.0, (u2 - u1) / clk / wall * 100.0)
        mb = round(r2 / 1048576.0, 1) if r2 else None
        out[p] = {"cpu": round(cpu, 1), "mem_mb": mb}
    return out


# Short human-readable role for each curated unit (Services tab "Info" column).
_UNIT_DESC = {
    "ssh": "Remote shell access",
    "cups": "Print service",
    "lightdm": "Login screen & session",
    "kiosk-admin": "Web dashboard & API",
    "kiosk-scheduler": "Display power schedule",
    "kiosk-vnc": "Remote desktop (VNC)",
}


def _browser_row(clk):
    """Pseudo-service row for the on-screen --kiosk browser (no systemd unit).

    Three states, surfaced to the panel as active/sub:
      running     — Chromium/Thorium process is live.
      starting    — a launcher (kiosk-launch.sh / kiosk-idle.py) is alive but no
                    browser PID yet: we're in the pre-browser launch window
                    (network gate up to 90s, xrandr, admin-wait) or relaunching
                    right after a crash. Panel renders this as an orange dot.
      stopped     — neither a browser nor a launcher is running.
    """
    try:
        rc, out = run(["pgrep", "-f", _BROWSER_PGREP])
        pids = [x for x in out.split() if x.isdigit()]
    except Exception:  # noqa: BLE001
        pids = []
    if pids:
        pid = int(pids[0])
        live = _pid_stats([pid], clk)
        st = live.get(pid) or {}
        up = "\u2014"
        try:
            with open("/proc/uptime") as f:
                sys_up = float(f.read().split()[0])
            with open("/proc/%d/starttime" % pid) as f:
                starttime = float(f.read().split()[1])
            up = _fmt_dur(max(0.0, sys_up - starttime / clk))
        except Exception:  # noqa: BLE001
            pass
        return {"name": "browser", "load": "loaded", "active": "active",
                "sub": "running", "pid": pid, "uptime": up,
                "desc": "On-screen kiosk app", "nrestarts": 0,
                "cpu": st.get("cpu"), "mem_mb": st.get("mem_mb")}
    # No browser PID yet — is a launcher still bringing it up?
    try:
        rc, out = run(["pgrep", "-f", r"(kiosk-launch\.sh|kiosk-idle\.py)"])
        launching = bool([x for x in out.split() if x.isdigit()])
    except Exception:  # noqa: BLE001
        launching = False
    if launching:
        return {"name": "browser", "load": "loaded", "active": "activating",
                "sub": "starting", "pid": None, "uptime": "\u2014",
                "desc": "On-screen kiosk app", "nrestarts": 0,
                "cpu": None, "mem_mb": None}
    # Browser has no systemd unit; report load='loaded' so the panel evaluates
    # it by its real running state (inactive/stopped) instead of treating a
    # placeholder '-' as a missing unit.
    return {"name": "browser", "load": "loaded", "active": "inactive",
            "sub": "stopped", "pid": None, "uptime": "\u2014",
            "desc": "On-screen kiosk app", "nrestarts": 0,
            "cpu": None, "mem_mb": None}


def browser_running():
    rc, _ = run(["pgrep", "-f", "(chromium|thorium).*--kiosk"])
    return rc == 0


def vnc_backend_up():
    # systemctl says kiosk-vnc is active as long as websockify lives — but if
    # x11vnc died (e.g. X wasn't ready at boot) the viewer still can't connect.
    # Only report VNC up when :5900 actually accepts a connection.
    import socket
    try:
        with socket.create_connection(("127.0.0.1", 5900), timeout=2):
            return True
    except OSError:
        return False


def printer_list():
    """Per-printer live state from `lpstat -p`.

    Lines look like:
      printer Fraktsedel is idle.  enabled since Fri 27 Nov ... CET
      printer HP disabled since Mon 01 Dec ... (PPD fetch failed)
    so parse name + state word + optional parenthesised reason.
    """
    rc, out = run(["lpstat", "-p"])
    printers = []
    # CUPS prints e.g. "Printer Fraktsedel is idle.  enabled since ..." or
    # "Printer HP disabled since ...". The status word and the enabled flag can
    # sit in different positions (the \"is\" is sometimes absent), so scan for
    # keywords instead of fixed indices. Match capital \"Printer\" tolerantly.
    STATE_WORDS = ("idle", "printing", "busy", "processing", "unavailable")
    for line in out.splitlines():
        parts = [p.rstrip(".") for p in line.split()]
        if len(parts) < 2 or parts[0].lower() != "printer":
            continue
        name = parts[1]
        state = "unknown"
        for w in STATE_WORDS:
            if w in parts:
                state = w
                break
        enabled = "enabled" in parts
        # online = accepting jobs and not reporting itself unavailable
        online = bool(enabled and state != "unavailable")
        reason_m = re.search(r"\(([^)]*)\)", line)
        printers.append({
            "name": name,
            "state": state,
            "enabled": enabled,
            "online": online,
            "reason": reason_m.group(1).strip() if reason_m else "",
        })
    return {"raw": out.strip(), "printers": printers}


def printer_queue(name):
    """Jobs currently queued on one printer: [(job_id, reason), ...]."""
    rc, out = run(["lpstat", "-o", name])
    jobs = []
    for line in out.splitlines():
        if not line.strip() or line.startswith("no "):
            continue
        parts = line.split(None, 2)
        job_id = parts[0] if parts else ""
        reason_m = re.search(r"\(([^)]*)\)", line)
        jobs.append((job_id, reason_m.group(1).strip() if reason_m else ""))
    return jobs


def wait_for_print_job(name, job_id, timeout=75):
    """Poll the queue until our job disappears (printed) or reports a failure.

    CUPS drops completed jobs from `lpstat -o`; failed ones stay with a
    parenthesised reason — so "gone" means success and "reason appeared"
    means failure. Returns (ok, message).
    """
    deadline = time.time() + timeout
    last_reason = ""
    while time.time() < deadline:
        time.sleep(2)
        mine = [j for j in printer_queue(name) if j[0] == job_id]
        if not mine:
            return True, "printed — job completed"
        # A failed job stays in the queue with a parenthesised reason (e.g.
        # "Printer server down"). Report it immediately instead of polling the
        # full timeout -- this is what turns 'online but won't print' from a 75s
        # hang into an instant, clear failure.
        failed = mine[-1][1]
        if failed:
            return False, f"print failed ({failed})"
        last_reason = failed or last_reason
    mine = [j for j in printer_queue(name) if j[0] == job_id]
    if not mine:
        return True, "printed — job completed"
    reason = mine[-1][1] or last_reason
    if reason:
        return False, f"still queued after {timeout}s ({reason})"
    return False, (f"still in queue after {timeout}s — no error reported by CUPS; "
                   f"check the printer itself")


_FAIL_REASONS = frozenset({
    # printer-state-reasons CUPS sets when a queue can't actually print. We use
    # these to fail a test print FAST with a clear reason instead of hanging for
    # 75s on a destination that is "enabled/online" in CUPS but unreachable.
    "destination-offline", "finding-printer", "processing-stopped",
    "no-connection", "host-unreachable", "printer-down", "port-unreachable",
    "none-or-unsupported-auth-methods", "authentication-required",
})


def printer_state_reasons(name):
    """CUPS printer-state-reasons for a queue (authoritative, port-independent)."""
    try:
        rc, out = run(["lpstat", "-p", name, "-l"])
        m = re.search(r"printer-state-reasons=([^\r\n]*)", out)
        if not m:
            return []
        return [r.strip().lower() for r in m.group(1).split(",") if r.strip()]
    except Exception:  # noqa: BLE001
        return []


def printer_unreachable_reason(name):
    """Human reason if the queue looks unreachable/offline, else ''.

    A CUPS queue can read as 'enabled / online' while its destination is down --
    e.g. an IPP print server that dropped off the network. CUPS records this in
    printer-state-reasons, so we fail fast with that instead of submitting a job
    that will stall for the full 75s wait.
    """
    for r in printer_state_reasons(name):
        if r in _FAIL_REASONS:
            return f"destination not reachable ({r.replace('-', ' ').title()})"
    return ""


_ESC_MAP = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"))


def _esc(s):
    """Minimal HTML escaping so printer config can't break the test page."""
    s = str(s)
    for a, b in _ESC_MAP:
        s = s.replace(a, b)
    return s


def _parse_printers_conf():
    """Parse /etc/cups/printers.conf (root-only) into {queue_name: fields}.

    This is CUPS's authoritative config file and carries every field the test
    page wants -- DeviceURI, MakeModel, Info, Location, State, Accepting, Reason
    and the Option/Attribute lines for current settings and toner levels. Unlike
    `lpstat -p <name> -l`, which omits these for network / implicitclass queues,
    it is complete and safe to read while cupsd runs (CUPS rewrites it atomically).
    Repeated keys (many Option lines) are kept as lists. Returns {} if unreadable.
    """
    path = "/etc/cups/printers.conf"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    printers = {}
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("<Printer ") and line.endswith(">"):
            cur = line[len("<Printer "):-1].strip()
            printers[cur] = {}
            continue
        if line == "</Printer>":
            cur = None
            continue
        if cur is None:
            continue
        key, _, val = line.partition(" ")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        prev = printers[cur].get(key)
        if isinstance(prev, list):
            prev.append(val)
        elif prev is None:
            printers[cur][key] = val
        else:
            printers[cur][key] = [prev, val]
    return printers


def _block_get(block, key):
    """Single value for a (possibly repeated) key in a parsed printers.conf block."""
    v = block.get(key)
    if isinstance(v, list):
        return v[-1] if v else ""
    return v or ""


def _split_csv(val):
    return [p.strip() for p in (val or "").split(",") if p.strip()]


def _clean_make_model(raw):
    """'HP Color LaserJet Pro MFP 4302, driverless, cups-filters 1.28.17' -> short."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    for sep in (", driverless", ", brltty"):
        idx = raw.find(sep)
        if idx != -1:
            return raw[:idx].strip()
    return raw


def _conf_reasons(block):
    """Reasons from the printers.conf 'Reason' field, e.g. 'off-line no-connection'."""
    r = (block.get("Reason") or "").strip().lower()
    if not r or r == "none":
        return []
    return [x for x in r.replace(",", " ").split() if x]


def _parse_conf_options(block):
    """Option KEY VALUE pairs from a printers.conf block into an ordered dict."""
    opts = {}
    raw = block.get("Option")
    items = raw if isinstance(raw, list) else ([raw] if raw else [])
    for item in items:
        if not item:
            continue
        parts = item.split(None, 1)
        if len(parts) == 2:
            opts[parts[0]] = parts[1].strip().strip('"')
    return opts


def _parse_markers(block):
    """Toner/ink levels from printers.conf 'Attribute marker-*' lines.

    Returns [{'name','color','level'}]; level -1 means unknown/unreported. CUPS
    escapes '#' as '\\#' in this file, so strip the leading backslash before use.
    """
    attrs = block.get("Attribute")
    items = attrs if isinstance(attrs, list) else ([attrs] if attrs else [])
    parsed = {}
    for item in items:
        if not item:
            continue
        parts = item.split(None, 1)
        if len(parts) == 2 and parts[0].startswith("marker-"):
            parsed[parts[0]] = parts[1].strip()

    def g(key):
        return _split_csv(parsed.get(key, ""))
    names, colors, levels, types = (g("marker-names"), g("marker-colors"),
                                    g("marker-levels"), g("marker-types"))
    out = []
    n = max(len(names), len(colors), len(levels))
    for i in range(n):
        name = names[i] if i < len(names) else "Marker %d" % (i + 1)
        raw_c = colors[i] if i < len(colors) and colors[i] else ""
        c = raw_c.lstrip("\\#").lower()
        if not c or raw_c.lower() == "none":
            c = "888888"
        level = -1
        if i < len(levels):
            try:
                level = int(levels[i])
            except ValueError:
                level = -1
        out.append({"name": name, "color": c or "888888", "level": level,
                    "type": types[i] if i < len(types) else ""})
    return out


def printer_config(name):
    """Gather a printer's live configuration for the test page (runs as root).

    Primary source is /etc/cups/printers.conf -- authoritative and complete even
    for network / implicitclass queues that `lpstat -l` omits. Falls back to
    lpstat/lpoptions if the file can't be read. A missing/unreachable printer
    just yields empty fields (and no exceptions).
    """
    cfg = {
        "name": name,
        "host": os.uname().nodename,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "device_uri": "", "model": "", "info": "", "location": "",
        "state": "", "enabled": False, "reasons": [], "options": {},
        "markers": [],
    }
    block = _parse_printers_conf().get(name) or {}

    cfg["device_uri"] = _block_get(block, "DeviceURI").strip()
    cfg["model"] = _clean_make_model(_block_get(block, "MakeModel"))
    cfg["info"] = _block_get(block, "Info").strip()
    cfg["location"] = _block_get(block, "Location").strip()

    state = (_block_get(block, "State") or "").strip().lower()
    if state in ("printing", "processing"):
        cfg["state"] = "printing"
    elif state == "offline":
        cfg["state"] = "offline"
    elif state == "idle":
        cfg["state"] = "idle"
    cfg["enabled"] = _block_get(block, "Accepting").strip().lower() == "yes"

    # Authoritative CUPS reasons (e.g. 'off-line', 'no-connection') rather than
    # any parenthetical that happens to sit in the Model/info line; fall back to
    # the printers.conf Reason field when lpstat exposes nothing.
    cfg["reasons"] = printer_state_reasons(name) or _conf_reasons(block)
    cfg["options"] = _parse_conf_options(block)
    cfg["markers"] = _parse_markers(block)

    # Fallbacks if printers.conf was unreadable: pull what lpstat can still give.
    if not cfg["device_uri"]:
        rc, out = run(["lpstat", "-p", name, "-v"])
        for line in out.splitlines():
            prefix = "device for " + name.lower() + ": "
            if line.lower().startswith(prefix):
                cfg["device_uri"] = line.split(":", 1)[1].strip()
                break
    if not cfg["model"]:
        rc, lo = run(["lpstat", "-p", name, "-l"])
        for line in lo.splitlines():
            low = line.strip().lower()
            if low.startswith("model:"):
                cfg["model"] = line.split(":", 1)[1].strip()
    return cfg


_TEST_PAGE_TEMPLATE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8">
<style>
@page { size: A4; margin: 14mm; }
* { box-sizing: border-box; }
body { font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
       margin: 0; color: #23303f; background: #fff; }
.hdr { display:flex; align-items:center; justify-content:space-between;
       padding: 0 0 16px; border-bottom: 3px solid #39cfaa; }
.brand { display:flex; align-items:center; gap: 10px; font-weight: 800;
         font-size: 20px; color: #10232c; letter-spacing: .3px; }
.brand .dot { width: 14px; height: 14px; border-radius: 50%;
              background: linear-gradient(135deg, #39cfaa, #2e86de);
              box-shadow: 0 0 0 4px rgba(57,207,170,.2); }
.ver { font-size: 12px; color: #6b7688; font-weight: 600;
       text-transform: uppercase; letter-spacing: .18em; }
.title { display:flex; align-items:center; justify-content:space-between;
         flex-wrap: wrap; gap: 12px; margin: 22px 0 24px; }
.title h1 { margin: 0; font-size: 30px; color: #10232c; font-weight: 800; }
.status { display:inline-flex; align-items:center; gap: 8px; padding: 8px 14px;
          border-radius: 999px; color: #fff; font-weight: 700; font-size: 13px; }
.status .live { width: 10px; height: 10px; border-radius: 50%; background: #fff; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 22px; }
.card { border: 1px solid #e3e8ef; border-radius: 12px; padding: 14px 16px;
        background: #fafbfc; }
.card .k { font-size: 11px; text-transform: uppercase; letter-spacing: .1em;
           color: #8a94a3; font-weight: 700; margin-bottom: 6px; }
.card .v { font-size: 14.5px; color: #1c2733; word-break: break-all; font-weight: 600; }
h2.section { font-size: 13px; text-transform: uppercase; letter-spacing: .12em;
             color: #6b7688; font-weight: 800; margin: 6px 0 12px;
             border-left: 4px solid #39cfaa; padding-left: 10px; }
.opt { display:flex; justify-content:space-between; gap: 12px; padding: 9px 0;
       border-bottom: 1px dashed #e6eaf0; font-size: 14px; }
.opt:last-child { border-bottom: none; }
.opt .k { color:#37434f; font-weight:600; }
.opt .v { color:#6b7688; font-weight:600;
          font-family: 'Cascadia Mono', Consolas, monospace; }
.swatches { display:flex; gap: 10px; margin: 4px 0 26px; }
.swatches .sw { width: 42px; height: 42px; border-radius: 10px;
                box-shadow: inset 0 0 0 1px rgba(0,0,0,.06); }
.bars { display:flex; flex-direction:column; gap: 10px; margin: 4px 0 26px; }
.bar { display:flex; align-items:center; gap: 10px; font-size: 13px; }
.bar .mc { width: 16px; height: 16px; border-radius: 4px; flex: 0 0 auto;
          box-shadow: inset 0 0 0 1px rgba(0,0,0,.08); }
.bar .lbl { width: 150px; color:#37434f; font-weight:600; white-space:nowrap;
           overflow:hidden; text-overflow:ellipsis; }
.bar .track { flex: 1 1 auto; height: 12px; background:#eef1f5;
              border-radius: 999px; overflow:hidden; }
.bar .fill { height:100%; border-radius: 999px; transition: width .4s ease; }
.bar .pct { width: 46px; text-align:right; color:#6b7688; font-weight:700;
           font-family: 'Cascadia Mono', Consolas, monospace; }
.half { line-height: 1.5; font-size: 13px; color:#586372; }
.foot { margin-top: 30px; padding-top: 14px; border-top: 2px solid #eef1f5;
        display:flex; justify-content:space-between; font-size: 11.5px; color:#8a94a3; }
</style>
</head>
<body>
  <header class="hdr">
    <div class="brand"><span class="dot"></span> Kiosk Control</div>
    <div class="ver">Printer Test Page</div>
  </header>

  <section class="title">
    <h1>{NAME}</h1>
    <span class="status" style="background:{SCOLOR}"><span class="live"></span>{LABEL}</span>
  </section>

  <div class="grid">
    <div class="card"><div class="k">Host</div><div class="v">{HOST}</div></div>
    <div class="card"><div class="k">Device URI</div><div class="v">{URI}</div></div>
    <div class="card"><div class="k">Model / Driver</div><div class="v">{MODEL}</div></div>
    <div class="card"><div class="k">State</div><div class="v">{STATE}</div></div>
    <div class="card"><div class="k">Location</div><div class="v">{LOC}</div></div>
    <div class="card"><div class="k">Info</div><div class="v">{INFO}</div></div>
  </div>

  <h2 class="section">Current Configuration</h2>
  <div>{ROWS}</div>

  <h2 class="section">Colour Check</h2>
  <div class="swatches">{SWATCHES}</div>

  <h2 class="section">Toner &amp; Consumables</h2>
  <div class="bars">{MARKERS}</div>

  <div class="foot">
    <span class="half">Generated {TIME}</span>
    <span class="half">Kiosk Control &middot; {HOST}</span>
  </div>
</body>
</html>"""


def _opt_label(key):
    """Human label for a printer option key, or the key itself if unknown."""
    return {
        "media": "Media / Page size",
        "pagesize": "Page size",
        "printer-resolution": "Resolution",
        "resolution": "Resolution",
        "print-color-mode": "Color mode",
        "cupscolormode": "Color mode",
        "duplex": "Duplex",
        "sides": "Sides",
        "output-bin": "Output bin",
        "number-up": "Pages per sheet",
    }.get(key.lower(), key)


def render_test_page_html(cfg):
    """Return a pretty, coloured HTML test page describing the printer."""
    name = _esc(cfg.get("name") or "Printer")
    host = _esc(cfg.get("host") or "?")
    uri = _esc((cfg.get("device_uri") or "").strip() or "n/a")
    model = _esc((cfg.get("model") or "").strip() or "unknown")
    info = _esc((cfg.get("info") or "").strip() or "\u2014")
    loc = _esc((cfg.get("location") or "").strip() or "n/a")
    time_s = _esc(cfg.get("time") or "?")
    enabled = bool(cfg.get("enabled"))
    reasons = cfg.get("reasons") or []
    state = (cfg.get("state") or "unknown").title()

    if not enabled:
        scolor, label = "#ff6b6b", "Offline"
    elif reasons:
        scolor, label = "#ffb400", "Attention: " + _esc(reasons[0])
    elif state.lower() == "printing":
        scolor, label = "#f5a623", "Printing\u2026"
    else:
        scolor, label = "#39cf8e", "Online \u2014 idle"

    opts = cfg.get("options") or {}
    ordered = ["media", "printer-resolution", "resolution", "print-color-mode",
               "cupscolormode", "duplex", "sides", "output-bin", "number-up"]
    used, rows, shown = set(), "", 0
    for k in ordered:
        if k in opts and opts[k] not in ("", "None"):
            rows += ('<div class="opt"><span class="k">%s</span>'
                     '<span class="v">%s</span></div>') % (_esc(_opt_label(k)),
                     _esc(opts[k]))
            shown += 1
            used.add(k.lower())
    # Any remaining options not in the curated list, sorted for stability.
    for k in sorted(opts):
        if k.lower() in used or opts[k] in ("", "None"):
            continue
        rows += ('<div class="opt"><span class="k">%s</span>'
                 '<span class="v">%s</span></div>') % (_esc(k), _esc(opts[k]))
        shown += 1
        used.add(k.lower())
    if not shown:
        rows = ('<div class="opt"><span class="k">Media</span>'
                '<span class="v">default (driver)</span></div>')

    # Toner / ink levels with colour bars (CMYK when the printer reports markers).
    bar_html, mshown = "", 0
    for m in (cfg.get("markers") or []):
        lvl = m.get("level")
        # Only show consumables the printer actually reports a level for.
        if not isinstance(lvl, int) or lvl < 0:
            continue
        color = m.get("color") or "888888"
        if not color.startswith("#"):
            color = "#" + color
        name_s = _esc(m.get("name") or "Marker")
        if isinstance(lvl, int) and lvl >= 0:
            pct = max(0, min(100, lvl))
            fill, pct_txt = ("width:%d%%" % pct, "%d%%" % pct)
        else:
            fill, pct_txt = "width:0%", "\u2014"
        bar_html += ('<div class="bar"><span class="mc" style="background:%s">'
                     '</span><span class="lbl">%s</span><span class="track">'
                     '<span class="fill" style="%s;background:%s"></span></span>'
                     '<span class="pct">%s</span></div>') % (color, name_s, fill,
                     color, pct_txt)
        mshown += 1
    if not mshown:
        bar_html = ('<div class="opt"><span class="k">Toner levels</span>'
                    '<span class="v">not reported by printer</span></div>')

    swatches = "".join('<span class="sw" style="background:%s"></span>' % c
                       for c in ("#ff4d4d", "#ffa502", "#ffd166",
                                 "#2ecd72", "#3aa3ff", "#a855f7"))

    data = {"NAME": name, "HOST": host, "URI": uri, "MODEL": model,
            "INFO": info, "LOC": loc, "STATE": state, "TIME": time_s,
            "SCOLOR": scolor, "LABEL": label, "ROWS": rows, "SWATCHES": swatches,
            "MARKERS": bar_html}
    html = _TEST_PAGE_TEMPLATE
    for k, v in data.items():
        html = html.replace("{" + k + "}", v)
    return html


def _render_test_pdf(html, pdf_path):
    """Render test-page HTML to a colour PDF via headless Chromium. Best effort."""
    html_path = "/tmp/kiosk-testpage.html"
    try:
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:  # noqa: BLE001
        return False
    udd = "/tmp/kiosk-chromium-%d" % os.getpid()
    try:
        os.makedirs(udd, exist_ok=True)
    except OSError:
        pass
    cmd = ["chromium", "--headless", "--disable-gpu", "--no-sandbox",
           "--hide-scrollbars", "--force-device-scale-factor=1",
           "--user-data-dir=" + udd,
           "--print-to-pdf=" + pdf_path,
           "file://" + html_path]
    try:
        run(cmd, timeout=40)
    except Exception:  # noqa: BLE001
        pass
    ok = os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 1024
    shutil.rmtree(udd, ignore_errors=True)
    return ok


def system_display_info():
    """Connected displays + link type (Wi-Fi vs wired) for the About page."""
    info = {"displays": [], "link_type": None, "ssid": None}
    env = x_env()
    rc, out = run(["xrandr", "--query"], env=env)
    if rc == 0:
        for line in out.splitlines():
            m = re.match(r"^(\S+) connected (\d+x\d+)\+\d+\+\d+", line)
            if m:
                info["displays"].append({"name": m.group(1), "resolution": m.group(2)})
    rc, out = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"])
    if rc == 0:
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and parts[2] == "connected":
                t = parts[1]
                info["link_type"] = ("wifi" if t == "wifi"
                                     else "ethernet" if t == "802-3-ethernet" else t)
    if info["link_type"] == "wifi":
        rc, out = run(["nmcli", "-t", "-f", "SSID", "device", "wifi"])
        if rc == 0 and out.strip():
            info["ssid"] = out.splitlines()[0]
    return info


def os_pretty_name():
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return None

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _rewrite_hosts(new_name):
    """Point /etc/hosts' 127.0.1.1 entry at the new name so local lookups and
    SMB/mDNS resolve under it. Best effort — never raises."""
    try:
        with open("/etc/hosts") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    out, changed = [], False
    for line in lines:
        s = line.strip()
        if s.startswith("127.0.1.1") and not s.startswith("#"):
            parts = s.split()
            rest = parts[2:] if len(parts) > 2 else []
            out.append(parts[0] + "\t" + new_name + ("  " + " ".join(rest) if rest else ""))
            changed = True
        else:
            out.append(line)
    if not changed:
        return
    try:
        with open("/etc/hosts", "w") as f:
            f.write("\n".join(out) + "\n")
    except OSError:
        pass


def set_hostname(new_name):
    """Apply a new host name so the device is found under it on the network
    (SMB share name + mDNS/PiName). Kernel name, /etc/hostname and discovery
    services are refreshed. Best effort; never raises."""
    if not new_name or not _HOSTNAME_RE.match(new_name):
        return False, "invalid hostname"
    rc, out = run(["hostnamectl", "set-hostname", new_name])
    if rc != 0:
        try:
            with open("/etc/hostname", "w") as f:
                f.write(new_name + "\n")
        except OSError:
            pass
        run(["hostname", new_name])
    else:
        try:
            with open("/etc/hostname", "w") as f:
                f.write(new_name + "\n")
        except OSError:
            pass
    _rewrite_hosts(new_name)
    for unit in ("smbd", "nmbd", "avahi-daemon"):
        run(["systemctl", "restart", unit])
    return True, "renamed to %s" % new_name


# ---------------------------------------------------------------------------
# Network management — NetworkManager (nmcli) for Wi-Fi + wired interfaces.
# nmcli works fine against a running NM daemon; connection profiles are plain
# files, so `con add/modify` also work offline (used by the provisioner).
# ---------------------------------------------------------------------------

def _valid_ip(s):
    if not re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}", s or ""):
        return False
    return all(0 <= int(p) <= 255 for p in (s or "").split("."))


def _netmask_to_prefix(netmask):
    parts = netmask.split(".")
    if len(parts) != 4:
        raise ValueError("invalid netmask")
    try:
        bits = "".join(format(int(p), "08b") for p in parts)
    except ValueError:
        raise ValueError("invalid netmask")
    if not re.fullmatch(r"1+0*", bits):
        raise ValueError("netmask must be contiguous (e.g. 255.255.255.0)")
    return str(bits.count("1"))


def _routable_ip():
    """Best-effort routable LAN IPv4 via the kernel routing table.

    `ip route get <any>` prints the source address the host would use to reach
    that destination, e.g. `... from 192.168.1.29 src 192.168.1.29 ...`.
    This is far more reliable than scanning parsed interface addresses, which
    has historically missed on the Pi and forced a 'no ip' fallback."""
    for target in ("1.1.1.1", "8.8.8.8", "deb.debian.org"):
        try:
            rc, out = run(["ip", "-4", "route", "get", str(target)])
        except Exception:  # noqa: BLE001
            rc, out = -1, ""
        if rc == 0 and "src" in out:
            m = re.search(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})", out)
            if m:
                return m.group(1)
    return ""


def _strip_cidr(addr):
    """'192.168.1.41/24' -> '192.168.1.41'."""
    return (addr or "").split("/")[0].strip()


def _local_ipv4():
    """Primary IPv4 of this device: best-effort routable LAN address via the
    kernel routing table (same method as the dashboard), falling back to the
    interface carrying the active NetworkManager connection, then any IPv4.
    '' only if no address can be determined (network not up yet)."""
    ip = _routable_ip()
    if ip:
        return ip
    try:
        data = net_overview()
    except Exception:  # noqa: BLE001
        data = None
    addrs = (data or {}).get("ipv4") or []
    active = (data or {}).get("active") or {}
    con_dev = next((d for d, c in active.items() if c and c != "--"), None)
    for a in addrs:
        if con_dev and a.get("iface") == con_dev:
            return _strip_cidr(a.get("addr", ""))
    if addrs:
        return _strip_cidr(addrs[0].get("addr", ""))
    return ""


def net_overview():
    rc, out = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"])
    interfaces = [dict(zip(("name", "type", "state"), l.split(":")))
                  for l in out.splitlines() if ":" in l]

    active = {}
    rc, out = run(["nmcli", "-t", "-f", "DEVICE,CONNECTION", "device"])
    for l in out.splitlines():
        d, _, c = l.partition(":")
        if c and c != "--":
            active[d] = c

    addrs = []
    # This iproute2 build prints nothing for `ip -4 -o addrshow`, so parse plain
    # `ip -4 addr` (multi-line): track the current interface, then grab each IPv4
    # ("inet") address. Loopback is skipped as noise.
    rc, out = run(["ip", "-4", "addr"])
    cur_iface = ""
    for l in out.splitlines():
        m = re.match(r"\s*\d+:\s+(\S+?)(?:<|\s)", l)
        if m:
            cur_iface = m.group(1)
        elif " inet " in l and "inet6" not in l:
            parts = l.split()
            addr = _strip_cidr(parts[1]) if len(parts) > 1 else ""
            if cur_iface != "lo" and not addr.startswith("127."):
                addrs.append({"iface": cur_iface, "addr": addr})

    gateway = ""
    rc, out = run(["ip", "-4", "route"])
    for l in out.splitlines():
        if l.startswith("default"):
            p = l.split()
            if len(p) > 2:
                gateway = p[2]
            break

    dns = []
    try:
        with open("/etc/resolv.conf", encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*nameserver\s+(\S+)", line)
                if m:
                    dns.append(m.group(1))
    except OSError:
        pass

    return {"interfaces": interfaces, "active": active,
            "ipv4": addrs, "gateway": gateway, "dns": dns}


def wifi_scan():
    rc, out = run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,BSSID",
                   "device", "wifi", "list"])
    nets = []
    for l in out.splitlines():
        parts = (l.split(":", 3) + [""] * 4)[:4]
        ssid, signal, sec, bssid = parts
        if not ssid:
            continue
        try:
            sig = int(signal)
        except ValueError:
            sig = 0
        nets.append({"ssid": ssid, "signal": sig,
                     "security": sec or "open", "bssid": bssid})
    best = {}
    for n in nets:  # dedupe by SSID, keep the strongest signal
        cur = best.get(n["ssid"])
        if cur is None or n["signal"] > cur["signal"]:
            best[n["ssid"]] = n
    return sorted(best.values(), key=lambda n: -n["signal"])


def wifi_saved():
    rc, out = run(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show"])
    saved = []
    for l in out.splitlines():
        parts = (l.split(":", 2) + [""] * 3)[:3]
        if len(parts) >= 2 and parts[1] == "802-11-wireless":
            saved.append({"name": parts[0], "device": parts[2] or None})
    return saved


def _wifi_device():
    rc, out = run(["nmcli", "-t", "-f", "DEVICE,TYPE", "device"])
    for l in out.splitlines():
        d, _, t = l.partition(":")
        if t == "wifi":
            return d
    return None


def _find_con_by_ssid(ssid):
    rc, out = run(["nmcli", "-t", "-f", "NAME,SSID", "connection", "show"])
    for l in out.splitlines():
        name, _, s = l.partition(":")
        if s == ssid:
            return name
    return None


def wifi_connect(ssid, password):
    if not isinstance(ssid, str) or not ssid \
            or len(ssid) > 64 or ssid.startswith("-"):
        raise ValueError("invalid SSID")
    dev = _wifi_device()
    if not dev:
        raise ValueError("no Wi-Fi adapter found on this machine")
    con_name = _find_con_by_ssid(ssid)
    if con_name is None:
        rc, out = run(["nmcli", "con", "add", "type", "wifi",
                       "con-name", ssid, "ssid", ssid])
        if rc != 0:
            raise ValueError(f"could not create Wi-Fi profile: {out.strip()}")
        con_name = ssid
    if password:
        run(["nmcli", "con", "modify", con_name,
             "802-11-wireless-security.psk", password])
    else:
        run(["nmcli", "con", "modify", con_name,
             "802-11-wireless-security.key-mgmt", "none"])
    cmd = ["nmcli", "dev", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    return run(cmd, timeout=90)


def wifi_disconnect(ssid):
    con_name = _find_con_by_ssid(ssid)
    if not con_name:
        raise ValueError("no saved network with that SSID")
    return run(["nmcli", "con", "down", con_name])


def wifi_remove(name):
    if not re.fullmatch(r"[A-Za-z0-9 _\-.]{1,63}", name or ""):
        raise ValueError("invalid connection name")
    return run(["nmcli", "con", "delete", name])


def eth_current():
    rc, out = run(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE",
                   "connection", "show"])
    con = None
    for l in out.splitlines():
        parts = (l.split(":", 2) + [""] * 3)[:3]
        if len(parts) >= 2 and parts[1] == "802-3-ethernet":
            con = parts[0]
            break
    if not con:
        return {"mode": None, "connection": None,
                "addresses": [], "gateway": None, "dns": []}
    rc, out = run(["nmcli", "-t", "-f",
                   "ipv4.method,ipv4.addresses,ipv4.gateway,dns",
                   "con", "show", con])
    method, addrs, gw, dns = (out.splitlines() + [""] * 4)[:4]
    return {"mode": method or None, "connection": con,
            "addresses": [a for a in addrs.split(",") if a],
            "gateway": gw or None,
            "dns": [d for d in dns.split(",") if d]}


def eth_apply(mode, address=None, netmask=None, gateway=None, dns=None):
    rc, out = run(["nmcli", "-t", "-f", "NAME,TYPE",
                   "connection", "show"])
    con = None
    for l in out.splitlines():
        name, _, t = l.partition(":")
        if t == "802-3-ethernet":
            con = name
            break
    if not con:
        rc, out = run(["nmcli", "con", "add", "type", "ethernet",
                       "con-name", "wired-kiosk", "ifname", "eth0"])
        if rc != 0:
            raise ValueError(f"could not create wired connection: {out.strip()}")
        con = "wired-kiosk"
    cmds = []
    if mode == "dhcp":
        cmds += [["nmcli", "con", "modify", con, "ipv4.method", "auto"],
                 ["nmcli", "con", "modify", con, "ipv6.method", "ignore"]]
    elif mode == "static":
        if not address or not netmask:
            raise ValueError("static mode needs an IP address and a netmask")
        prefix = _netmask_to_prefix(netmask)
        cmds += [["nmcli", "con", "modify", con, "ipv4.method", "manual"],
                 ["nmcli", "con", "modify", con, "ipv4.addresses",
                  f"{address}/{prefix}"]]
        if gateway:
            cmds.append(["nmcli", "con", "modify", con,
                         "ipv4.gateway", gateway])
        else:
            cmds.append(["nmcli", "con", "modify", con, "ipv4.gateway", ""])
        cmds.append(["nmcli", "con", "modify", con, "ipv4.dns",
                     ",".join(dns or [])])
    else:
        raise ValueError("mode must be 'dhcp' or 'static'")
    for c in cmds:
        rc, out = run(c)
        if rc != 0:
            raise ValueError(f"nmcli failed: {out.strip()}")
    rc, out = run(["nmcli", "con", "up", con], timeout=90)  # apply now
    return {"ok": True, "detail": out.strip() or "applied"}


class Handler(BaseHTTPRequestHandler):
    server_version = "KioskAdmin/1.0"

    # ---------- plumbing ----------

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj), headers=headers)

    def _read_json_body(self, limit=65536):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _token_from_cookie(self):
        cookie = self.headers.get("Cookie", "")
        m = re.search(r"kiosk_session=([0-9a-f]+)", cookie)
        return m.group(1) if m else None

    def _session_token(self):
        # X-Kiosk-Token header works even when the browser blocks cookies;
        # fall back to the session cookie for compatibility.
        h = self.headers.get("X-Kiosk-Token", "") or ""
        if re.fullmatch(r"[0-9a-f]{64}", h):
            return h
        return self._token_from_cookie()

    def _authorized(self):
        tok = self._session_token()
        if not tok:
            return False
        with _SESSION_LOCK:
            exp = _TOKENS.get(tok)
            if exp is None or exp < time.time():
                _TOKENS.pop(tok, None)
                return False
        return True

    def log_message(self, fmt, *args):  # quieter access log
        log(f"{self.address_string()} {fmt % args}")

    # ---------- static ----------

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._serve_admin()
        elif path == "/demo":
            self._serve_static("demo.html")
        elif path == "/about":
            self._serve_about()
        elif path == "/boot-image":  # public — used by the splash page
            self.serve_boot_image()
        elif path == "/admin.css":   # public — admin panel stylesheet
            self._serve_asset("admin.css", "text/css")
        elif path == "/admin-ui.js":  # public — admin panel JavaScript
            self._serve_asset("admin-ui.js", "application/javascript")
        elif path == "/logo.svg":     # public — brand logo (favicon, about page)
            self._serve_asset("logo.svg", "image/svg+xml")
        elif path == "/logo-mark.svg":  # public — compact logo mark for small headers
            self._serve_asset("logo-mark.svg", "image/svg+xml")
        elif path.startswith("/fonts/"):  # public — bundled web fonts (offline-safe)
            self._serve_font(path[len("/fonts/"):])
        elif path == "/splash":     # public — loaded by chromium at boot
            self.serve_splash()
        elif path == "/api/status":  # public health endpoint
            self.api_status()
        elif path == "/api/services":  # public — Services tab (unit health/uptime)
            self.api_services()
        elif path == "/api/network":  # public — About/boot page shows this device IP
            self.api_network_overview()
        else:
            if not self._authorized():
                return self._json(401, {"error": "unauthorized"})
            if path == "/api/config":
                self.api_get_config()
            elif path == "/api/schedule":
                self.api_schedule_status()
            elif path == "/api/printers":
                self.api_printers_list()
            elif path == "/api/outputs":
                self.api_outputs()
            elif path == "/api/updates/status":
                self.api_updates_status()
            elif path == "/api/updates/browser":
                self.api_browser_status()
            elif path == "/api/selfupdate/status":
                self.api_selfupdate_status()
            elif path == "/api/selfupdate/commits":
                self.api_selfupdate_commits()
            elif path == "/api/selfupdate/token":
                self.api_selfupdate_token_get()
            elif path == "/api/selfupdate/channel":
                self.api_selfupdate_channel_get()
            elif path == "/api/logs":
                self.api_logs()
            elif path == "/api/processes":
                self.api_processes()
            elif path == "/api/time":
                self.api_time_get()
            elif path == "/api/system/ssh":
                self.api_ssh_state()
            elif path == "/api/config/download":
                self.api_config_download()
            elif path == "/api/network":
                self.api_network_overview()
            elif path == "/api/network/ethernet":
                self.api_ethernet_get()
            elif path.startswith("/novnc/"):
                self._serve_novnc(path[len("/novnc/"):])
            elif path == "/api/vnc/status":
                self.api_vnc_status()
            elif path == "/ws/terminal":
                return self.ws_terminal()
            else:
                self._json(404, {"error": "not found"})

    # ---------- admin.html (version + commit injected) ----------

    @staticmethod
    def _commit_hash():
        """Short git commit this build was deployed with. Written by the
        deploy script at deploy time; refreshed by a self-update; absent -> None."""
        return device_commit_hash()

    def _serve_admin(self):
        """Serve admin.html with the login footer filled from live values:
        'v<version> &middot; <commit>'. Version comes from config.json on the
        device; commit is read from the COMMIT file written at deploy time."""
        fp = os.path.join(WEB_ROOT, "admin.html")
        try:
            with open(fp, "rb") as f:
                data = f.read()
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": "admin.html missing"})
        version = "v" + str(selfupdate_installed_version())
        commit = self._commit_hash() or ""
        footer = "%s &middot; %s" % (version, commit) if commit else version
        text = data.decode("utf-8").replace("{{FOOTER}}", footer)
        self._send(200, text.encode("utf-8"),
                   ctype="text/html; charset=utf-8")

    def _serve_static(self, name):
        fp = os.path.join(WEB_ROOT, name)
        if not os.path.isfile(fp):
            return self._json(500, {"error": f"{name} missing in {WEB_ROOT}"})
        with open(fp, "rb") as f:
            data = f.read()
        ctype = ("text/html" if name.endswith(".html") else
                 "application/octet-stream")
        self._send(200, data, ctype=ctype)

    def _serve_about(self):
        """Render /about with this device's live IPv4 injected, so a fresh boot
        shows an easy 'connect here' address before configuration."""
        fp = os.path.join(WEB_ROOT, "about.html")
        try:
            with open(fp, encoding="utf-8") as f:
                html = f.read()
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": f"about.html missing in {WEB_ROOT}: {e!r}"})
        ip = _local_ipv4()
        admin_url = ("http://%s:8080" % ip) if ip else ""
        html = (html.replace("__KIOSK_IP__", ip or "(not detected yet)")
                    .replace("__KIOSK_ADMIN_URL__", admin_url))
        self._send(200, html.encode("utf-8"), ctype="text/html; charset=utf-8")

    def _serve_asset(self, name, ctype):
        """Serve a bundled admin asset (CSS/JS) from WEB_ROOT.

        Intentionally NOT cached: self-update swaps these files atomically and
        restarts kiosk-admin, so the browser must always re-fetch them or it will
        keep serving stale JS/CSS across deploys. The files are tiny and served
        over localhost, so caching gives no real benefit."""
        fp = os.path.join(WEB_ROOT, name)
        if not os.path.isfile(fp):
            return self._json(404, {"error": f"{name} missing in {WEB_ROOT}"})
        with open(fp, "rb") as f:
            data = f.read()
        # _send() already sets Cache-Control: no-store; do not override it.
        self._send(200, data, ctype=ctype)

    def _serve_font(self, name):
        safe = os.path.basename(name)
        if not safe or "/" in safe or not safe.endswith(".woff2"):
            return self._json(404, {"error": "not found"})
        fp = os.path.join(WEB_ROOT, "fonts", safe)
        if not os.path.isfile(fp):
            return self._json(404, {"error": "font missing"})
        with open(fp, "rb") as f:
            data = f.read()
        # _send() already sets Cache-Control: no-store; do not override it.
        self._send(200, data, ctype="font/woff2")

    # ---------- auth ----------

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/login":
                return self.api_login()
            if not self._authorized():
                return self._json(401, {"error": "unauthorized"})
            if path == "/api/logout":
                tok = self._session_token()
                with _SESSION_LOCK:
                    _TOKENS.pop(tok, None)
                    _save_sessions()
                return self._json(200, {"ok": True})
            if path == "/api/config":
                return self.api_put_config()
            if path == "/api/kiosk/restart":
                return self.api_kiosk_restart()
            if path == "/api/services":
                return self.api_services_set()
            if path == "/api/vnc/token":
                return self.api_vnc_token_set()
            if path == "/api/display/power":
                return self.api_display_power()
            if path == "/api/boot-image":
                return self.api_boot_image_upload()
            if path == "/api/system/reboot":
                return self.api_system_reboot()
            if path == "/api/system/shutdown":
                return self.api_system_shutdown()
            if path == "/api/updates/check":
                return self._start_apt("update", ["apt-get", "update"])
            if path == "/api/updates/install":
                return self._start_apt(
                    "upgrade",
                    # env must be cmd[0] so it runs and sets the var for bash;
                    # previously the env-assignment string was cmd[0], so subprocess
                    # tried to execute a program named "DEBIAN_FRONTEND=noninteractive"
                    # -> FileNotFoundError, and every install failed.
                    ["env", "DEBIAN_FRONTEND=noninteractive",
                     "bash", "-c",
                     "export DEBIAN_FRONTEND=noninteractive;"
                     " apt-get upgrade -y"])
            if path == "/api/updates/browser":
                return self._start_browser_install()
            if path == "/api/selfupdate/check":
                return self._start_selfupdate("check")
            if path == "/api/selfupdate/update":
                return self._start_selfupdate("update")
            if path == "/api/selfupdate/token":
                return self.api_selfupdate_token_set()
            if path == "/api/selfupdate/channel":
                return self.api_selfupdate_channel_set()
            if path == "/api/screenshot":
                return self.api_screenshot()
            if path == "/api/time/set":
                return self.api_time_set()
            if path == "/api/time/sync":
                return self.api_time_sync()
            if path == "/api/system/ssh":
                return self.api_ssh_set()
            if path == "/api/config/upload":
                return self.api_config_upload()
            if path == "/api/printers/add":
                return self.api_printer_add()
            if path == "/api/printers/test":
                return self.api_printer_test()
            if path == "/api/password":
                return self.api_password_change()
            if path == "/api/network/wifi/scan":
                return self.api_wifi_scan()
            if path == "/api/network/wifi/connect":
                return self.api_wifi_connect()
            if path == "/api/network/wifi/disconnect":
                return self.api_wifi_disconnect()
            if path == "/api/network/ethernet":
                return self.api_ethernet_set()
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log(f"ERROR {path}: {e!r}")
            return self._json(500, {"error": "internal error"})
        return self._json(404, {"error": "not found"})

    def do_PUT(self):
        path = urlparse(self.path).path
        try:
            if not self._authorized():
                return self._json(401, {"error": "unauthorized"})
            if path == "/api/config":
                return self.api_put_config()
            if path == "/api/password":
                return self.api_password_change()
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log(f"ERROR PUT {path}: {e!r}")
            return self._json(500, {"error": "internal error"})
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.match(r"^/api/printers/([^/]+)$", path)
        mw = re.match(r"^/api/network/wifi/([^/]+)$", path)
        if not m and not mw:
            return self._json(404, {"error": "not found"})
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        try:
            if mw:  # remove a saved Wi-Fi profile
                name = unquote(mw.group(1))
                rc, out = wifi_remove(name)
                return self._json(200, {"ok": rc == 0,
                                        "detail": out.strip()})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        name = unquote(m.group(1))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name):
            return self._json(400, {"error": "invalid printer name"})
        # lpadmin -x takes the BARE queue name; a slash in the name fails
        # CUPS's validate_name() ("Printer name can only contain printable characters.")
        rc, out = run(["lpadmin", "-x", name])
        cfg = load_config()
        cfg["printers"] = [p for p in cfg.get("printers", [])
                           if p.get("name") != name]
        save_config(cfg)
        return self._json(200, {"ok": rc == 0, "detail": out.strip()})

    # ---------- api ----------

    def api_login(self):
        body = self._read_json_body()
        pw = body.get("password", "")
        if not isinstance(pw, str) or len(pw) > 256:
            return self._json(400, {"error": "bad request"})
        # rate limit: max 10 attempts / 10 min per client
        now = time.time()
        _LOGIN_ATTEMPTS[:] = [t for t in _LOGIN_ATTEMPTS if now - t < 600]
        cfg = load_config()
        if check_password(cfg, pw):
            tok = secrets.token_hex(32)
            with _SESSION_LOCK:
                _TOKENS[tok] = now + TOKEN_TTL
                _save_sessions()
            # token is returned in the body too so clients whose browsers
            # block cookies can still authenticate via X-Kiosk-Token header
            return self._json(200, {"ok": True, "token": tok},
                              headers={"Set-Cookie":
                                       f"kiosk_session={tok}; Path=/; "
                                       "HttpOnly; SameSite=Strict"})
        _LOGIN_ATTEMPTS.append(now)
        if len(_LOGIN_ATTEMPTS) >= 10:
            return self._json(429, {"error": "too many attempts"})
        return self._json(401, {"error": "wrong password"})

    def api_get_config(self):
        cfg = load_config()
        out = json.loads(json.dumps(cfg))  # deep copy
        if out.get("auth", {}).get("password_hash"):
            out["auth"] = {"password_set": True}
        # Expose the build's short git hash so the header version pill can show
        # v{version}-{hash} (e.g. v2.6.5-e3fa212). Read from the COMMIT marker
        # written at install/self-update time; empty string if absent.
        out["commit"] = device_commit_hash() or ""
        return self._json(200, out)

    def api_put_config(self):
        body = self._read_json_body()
        section = body.get("section")
        value = body.get("value")
        if section not in ("kiosk", "display", "system", "schedule", "updates"):
            return self._json(400, {"error": "unknown section"})
        if not isinstance(value, dict):
            return self._json(400, {"error": "value must be an object"})

        cfg = load_config()
        merged = {**cfg.get(section, {}), **value}

        # validate per-section
        if section == "kiosk":
            url = str(merged.get("url", ""))
            if not re.match(r"^(https?|file)://\S+$", url):
                return self._json(400, {"error": "invalid kiosk.url"})
            flags = merged.get("browser_flags")
            if not isinstance(flags, list) or \
               any(not isinstance(f, str) for f in flags):
                return self._json(400, {"error": "browser_flags must be a list of strings"})
            # browser: which browser to launch — "thorium" (default) or "chromium".
            _cur = merged.get("browser") or "thorium"
            if str(_cur).lower() not in ("thorium", "chromium"):
                return self._json(400, {"error": "kiosk.browser must be 'thorium' or 'chromium'"})
            merged["browser"] = str(_cur).lower()
            pages = merged.get("pages")
            if pages is not None:
                if not isinstance(pages, list) or len(pages) > 20 or \
                   any(not re.match(r"^(https?|file)://\S+$", str(u)) for u in pages):
                    return self._json(400,
                        {"error": "kiosk.pages must be a list of up to 20 http(s)/file URLs"})
            # rotate_seconds is the current unit. Legacy configs may still send
            # or store rotate_minutes — convert those to seconds on save. An
            # explicitly sent rotate_seconds always takes precedence.
            if "rotate_minutes" in value and "rotate_seconds" not in value:
                try:
                    rm = float(value["rotate_minutes"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "kiosk.rotate_minutes must be a number"})
                if not (0 <= rm <= 1440):
                    return self._json(400, {"error": "rotate_minutes must be 0..1440"})
                merged["rotate_seconds"] = rm * 60
            elif "rotate_minutes" in merged and "rotate_seconds" not in value:
                try:
                    rm = float(merged["rotate_minutes"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "kiosk.rotate_minutes must be a number"})
                if not (0 <= rm <= 1440):
                    return self._json(400, {"error": "rotate_minutes must be 0..1440"})
                merged["rotate_seconds"] = rm * 60
            merged.pop("rotate_minutes", None)
            try:
                rs = float(merged.get("rotate_seconds", 0) or 0)
            except (TypeError, ValueError):
                return self._json(400, {"error": "kiosk.rotate_seconds must be a number"})
            if not (0 <= rs <= 86400):
                return self._json(400, {"error": "rotate_seconds must be 0..86400"})
            # idle_timeout: seconds of no input before the browser returns to the
            # home page. 0 disables it (behaves exactly as before). The kiosk
            # launcher runs a stdlib-only input-idle detector for this.
            try:
                it = int(merged.get("idle_timeout", 0) or 0)
            except (TypeError, ValueError):
                return self._json(400, {"error": "kiosk.idle_timeout must be a whole number"})
            if not (0 <= it <= 86400):
                return self._json(400, {"error": "idle_timeout must be 0..86400"})
            merged["idle_timeout"] = it
            if "enabled" in merged and not isinstance(merged["enabled"], bool):
                return self._json(400, {"error": "kiosk.enabled must be true/false"})
        elif section == "display":
            scale = float(merged.get("scale", 1.0))
            if not (0.5 <= scale <= 3.0):
                return self._json(400, {"error": "scale must be 0.5..3.0"})
            outs = merged.get("outputs")
            if isinstance(outs, dict) and outs:
                # multi-monitor: per-output settings
                for name, o in outs.items():
                    if not isinstance(o, dict):
                        return self._json(400,
                                          {"error": f"invalid output {name}"})
                    res = str(o.get("resolution", ""))
                    if not re.fullmatch(r"\d{2,5}x\d{2,5}", res):
                        return self._json(400,
                                          {"error": f"invalid resolution for {name}"})
                    rate = int(o.get("refresh_rate", 60))
                    if not (30 <= rate <= 144):
                        return self._json(400,
                                          {"error": f"bad refresh_rate for {name}"})
                    rot = o.get("rotation")
                    if rot not in (0, 90, 180, 270):
                        return self._json(400,
                                          {"error": f"invalid rotation for {name}"})
                    pos = o.get("pos")
                    if pos is not None and (not isinstance(pos, list) or
                                           len(pos) != 2 or
                                           any(not isinstance(v, int)
                                               for v in pos)):
                        return self._json(400,
                                          {"error": f"invalid pos for {name}"})
            else:
                # legacy single-display fields (applied to first output)
                res = str(merged.get("resolution", ""))
                if not re.fullmatch(r"\d{2,5}x\d{2,5}", res):
                    return self._json(400, {"error": "invalid resolution (WxH)"})
                rate = int(merged.get("refresh_rate", 60))
                if not (30 <= rate <= 144):
                    return self._json(400,
                                      {"error": "refresh_rate must be 30..144"})
                rot = merged.get("rotation")
                if rot not in (0, 90, 180, 270):
                    return self._json(400,
                                      {"error": "rotation must be 0/90/180/270"})
            # cursor auto-hide: 0 disables it (cursor stays visible); otherwise
            # seconds of no movement before the pointer hides. Default 30s.
            if "cursor_autohide" in merged and not isinstance(merged["cursor_autohide"], bool):
                return self._json(400, {"error": "display.cursor_autohide must be true/false"})
            try:
                _cis = int(float(merged.get("cursor_idle_seconds", 30) or 0))
            except (TypeError, ValueError):
                return self._json(400, {"error": "display.cursor_idle_seconds must be a whole number"})
            if not (0 <= _cis <= 86400):
                return self._json(400, {"error": "cursor_idle_seconds must be 0..86400"})
            merged["cursor_idle_seconds"] = _cis
        elif section == "system":
            host = str(merged.get("hostname", ""))
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", host):
                return self._json(400, {"error": "invalid hostname"})
        elif section == "schedule":
            for key in ("display_off_times", "display_on_times"):
                v = merged.get(key)
                if v is None:
                    # Allow saving one schedule list without the other; the
                    # scheduler already treats a missing list as empty (no events).
                    merged[key] = []
                    continue
                if not isinstance(v, list) or len(v) > 24:
                    return self._json(400,
                                      {"error": f"{key} must be a list of times"})
                for t in v:
                    if not (isinstance(t, str) and
                            re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", t)):
                        return self._json(400,
                                          {"error": f"invalid time {t!r} in {key}"})
            rb = merged.get("auto_reboot_time")
            if rb not in (None, "") and \
               not re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", str(rb)):
                return self._json(400, {"error": "invalid auto_reboot_time"})
        elif section == "updates":
            if not isinstance(merged.get("auto_update"), bool):
                return self._json(400, {"error": "updates.auto_update must be true/false"})
            if not isinstance(merged.get("auto_install"), bool):
                return self._json(400, {"error": "updates.auto_install must be true/false"})
            try:
                iv = int(merged.get("interval_minutes", 0) or 0)
            except (TypeError, ValueError):
                return self._json(400, {"error": "updates.interval_minutes must be a whole number"})
            if not (1 <= iv <= 1440):
                return self._json(400, {"error": "updates.interval_minutes must be 1..1440"})
            merged["interval_minutes"] = iv

        old_host = None
        if section == "system":
            old_host = (cfg.get("system") or {}).get("hostname")
        cfg[section] = merged
        save_config(cfg)
        if section == "kiosk":
            # Keep the Chromium stylesheet in sync immediately (root write), so a
            # page_css change takes effect on the next browser launch without
            # relying on kiosk-launch.sh regenerating it during relaunch.
            _write_page_css(cfg)

        detail = {}
        if section == "display":
            ok, msg = xrandr_apply(merged)
            detail["display_applied"] = {"ok": ok, "detail": msg}
        elif section == "system":
            new_host = merged.get("hostname")
            if new_host and new_host != old_host:
                ok, msg = set_hostname(new_host)
                detail["hostname_applied"] = {"ok": ok, "detail": msg}
        log(f"config updated: {section}")
        return self._json(200, {"ok": True, **detail})

    @staticmethod
    def _cpu_sample():
        """One /proc/stat snapshot: (total_ticks, [per-core ticks])."""
        cores = []
        total = None
        try:
            with open("/proc/stat") as f:
                for line in f:
                    if not line.startswith("cpu"):
                        continue
                    fields = [int(x) for x in line.split()[1:]]
                    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
                    busy = sum(fields) - idle
                    entry = (busy, idle)
                    if line.startswith("cpu "):
                        total = entry
                    else:
                        cores.append(entry)
        except OSError:
            pass
        return total, cores

    @staticmethod
    def _pct(busy, idle):
        # Defensive clamp: a jiffies delta should never yield >100% (busy+idle==tot),
        # but guard anyway so a transient counter hiccup can't render an impossible
        # header value like "CPU 150%".
        tot = busy + idle
        if tot <= 0:
            return 0
        p = round(100.0 * busy / tot)
        return max(0, min(100, p))

    # Representative CPU clock (single value; ARM cores all track the same
    # governor point on a kiosk). kHz via cpufreq, else /proc/cpuinfo MHz.
    @staticmethod
    def _cpu_freq_mhz():
        try:
            with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_current_freq") as f:
                return round(int(f.read().strip()) / 1000.0, 1)
        except (OSError, ValueError):
            pass
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.lower().startswith("cpu MHz"):
                        return round(float(line.split(":")[1].strip()), 1)
        except OSError:
            pass
        return None

    # Instantaneous draw from RAPL (intel-rapl:0 / amd-rapl:0) by differencing
    # the energy counter over the poll interval. Returns None where no powercap
    # device exists — a stock Raspberry Pi has no universal watt sensor, so this
    # is genuinely "not measurable" rather than faked to zero.
    _RAPL_STATE = {}

    @staticmethod
    def _rapl_watts():
        for rapl in ("intel-rapl:0", "amd-rapl:0"):
            base = f"/sys/class/powercap/{rapl}"
            try:
                with open(f"{base}/energy_uj") as f:
                    uj = int(f.read().strip())
                with open(f"{base}/time_uj") as f:
                    tu = int(f.read().strip())
            except (OSError, ValueError):
                continue
            prev = Handler._RAPL_STATE.get(rapl)
            if prev:
                dt_us = max(tu - prev[0], 1)      # microseconds elapsed
                d_uj = uj - prev[1]                # microjoules used
                watts = round((d_uj / 1e6) / (dt_us / 1e6), 2)
                if watts >= 0:
                    Handler._RAPL_STATE[rapl] = (tu, uj)
                    return watts
            Handler._RAPL_STATE[rapl] = (tu, uj)
        return None

    def system_metrics(self):
        """Dashboard metrics: uptime, per-core CPU load (two samples),
        memory, disk usage and network interfaces."""
        m = {"uptime_seconds": None, "cpu": {}, "memory": {}, "disk": [],
             "interfaces": [], "net": {}, "loadavg": None, "diskio": {}}
        try:
            with open("/proc/uptime") as f:
                m["uptime_seconds"] = int(float(f.read().split()[0]))
        except (OSError, ValueError):
            pass
        t1, c1 = self._cpu_sample()
        # run the slow subprocesses during the CPU sampling window
        f_df = _POOL.submit(run, ["df", "-B1", "--output=target,size,used,pcent"])
        f_ip = _POOL.submit(run, ["ip", "-j", "addr"])
        time.sleep(0.5)   # CPU sampling window
        t2, c2 = self._cpu_sample()
        if t1 and t2:
            m["cpu"] = {"total_pct": self._pct(t2[0] - t1[0], t2[1] - t1[1]),
                        "cores": [self._pct(b2 - b1, i2 - i1)
                                 for (b1, i1), (b2, i2) in zip(c1, c2)]}
        # x86 reports "model name"; Raspberry Pi / ARM reports "Model". Try the
        # former first, fall back to the latter so MODEL is never blank on a Pi.
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        m["cpu_model"] = line.split(":", 1)[1].strip()
                        break
        except OSError:
            pass
        if not m.get("cpu_model"):
            try:
                with open("/proc/cpuinfo") as f:
                    for line in f:
                        if line.lower().startswith("model"):
                            m["cpu_model"] = line.split(":", 1)[1].strip()
                            break
            except OSError:
                pass
        try:
            with open("/proc/meminfo") as f:
                info = {}
                for line in f:
                    k, v = line.split(":", 1)
                    if k in ("MemTotal", "MemAvailable", "Buffers", "Cached",
                             "SwapTotal", "SwapFree"):
                        info[k] = int(v.strip().split()[0]) * 1024
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", 0)
            m["memory"] = {"total": total, "used": max(total - avail, 0),
                           "available": avail,
                           "buffers": info.get("Buffers", 0),
                           "cached": info.get("Cached", 0),
                           "swap_total": info.get("SwapTotal", 0),
                           "swap_used": max(info.get("SwapTotal", 0) - info.get("SwapFree", 0), 0)}
        except (OSError, ValueError):
            pass
        rc, out = f_df.result()
        if rc == 0:
            for line in out.strip().splitlines()[1:]:
                parts = line.split()
                # only real root/boot filesystems (skip tmpfs/overlay noise)
                if len(parts) >= 4 and parts[0] in ("/", "/boot"):
                    try:
                        pcent = int(str(parts[3]).rstrip("%"))
                        m["disk"].append({"mount": parts[0], "size": int(parts[1]),
                                          "used": int(parts[2]), "pcent": pcent})
                    except ValueError:
                        pass
        rc, out = f_ip.result()
        if rc == 0:
            try:
                for iface in json.loads(out):
                    addrs = []
                    for a in iface.get("addr_info", []):
                        if a.get("family") in ("inet", "inet6") and \
                           not str(a.get("local")).startswith(("fe80", "::1")):
                            addrs.append({"family": a["family"], "address": a.get("local")})
                    m["interfaces"].append({
                        "name": iface.get("ifname"),
                        "state": iface.get("flags", []),
                        "up": "UP" in iface.get("flags", []),
                        "mtu": iface.get("mtu"),
                        "addresses": addrs,
                    })
            except (ValueError, KeyError):
                pass
        # cumulative network byte counters (all non-loopback interfaces)
        try:
            rx = tx = 0
            with open("/proc/net/dev") as f:
                for line in f.readlines()[2:]:
                    name, _, data = line.partition(":")
                    if name.strip() == "lo" or not data:
                        continue
                    cols = [c.strip() for c in data.split()]
                    if len(cols) >= 9:
                        rx += int(cols[0])   # rx_bytes
                        tx += int(cols[8])   # tx_bytes
            m["net"] = {"rx_bytes": rx, "tx_bytes": tx}
        except (OSError, ValueError):
            pass
        # load average (btop top bar)
        try:
            with open("/proc/loadavg") as f:
                parts = f.read().split()[:3]
            m["loadavg"] = {"l1": float(parts[0]), "l5": float(parts[1]),
                            "l15": float(parts[2])}
        except (OSError, ValueError):
            pass
        # cumulative disk I/O bytes for the device backing /
        try:
            dev = None
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == "/":
                        dev = parts[0]
                        break
            if dev and not dev.startswith(("tmpfs", "overlay", "squashfs")):
                name = dev.rsplit("/", 1)[-1]              # vda, mmcblk0p2, nvme0n1p2
                base = re.sub(r"\d+$", "", name) or name   # strip partition number
                rd = wr = 0
                with open("/proc/diskstats") as f:
                    for line in f:
                        cols = line.split()
                        if len(cols) >= 10 and cols[2].startswith(base):
                            rd += int(cols[5]) * 512    # sectors read
                            wr += int(cols[9]) * 512   # sectors written
                m["diskio"] = {"rd_bytes": rd, "wr_bytes": wr, "device": dev}
        except (OSError, ValueError):
            pass

        # /proc/stat cumulative counters — the UI derives rates between polls
        try:
            stat = {}
            with open("/proc/stat") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] in ("ctxt", "intr", "procs_running", "procs_blocked"):
                        try:
                            stat[parts[0]] = int(parts[1])
                        except ValueError:
                            pass
            if stat:
                m["stat"] = stat
        except OSError:
            pass

        # TCP connection counts across tcp + tcp6 (state 01=ESTABLISHED, 0A=LISTEN)
        try:
            est = listen = 0
            for path in ("/proc/net/tcp", "/proc/net/tcp6"):
                with open(path) as f:
                    next(f, None)
                    for line in f:
                        cols = line.split()
                        if len(cols) >= 4 and cols[3] == "01":
                            est += 1
                        elif len(cols) >= 4 and cols[3] == "0A":
                            listen += 1
            m["tcp"] = {"established": est, "listening": listen}
        except OSError:
            pass

        # cumulative network errors/drops across all interfaces
        try:
            rx_errs = tx_errs = rx_drop = tx_drop = 0
            with open("/proc/net/dev") as f:
                for line in list(f)[2:]:
                    if ":" not in line:
                        continue
                    c = line.split(":", 1)[1].split()
                    if len(c) >= 12:
                        rx_errs += int(c[2]); rx_drop += int(c[3])
                        tx_errs += int(c[10]); tx_drop += int(c[11])
            m["neterr"] = {"rx_errs": rx_errs, "tx_errs": tx_errs,
                           "rx_drop": rx_drop, "tx_drop": tx_drop}
        except (OSError, ValueError):
            pass
        return m

    @staticmethod
    def _service_states(units):
        # query all units in parallel — sequential systemctl calls add up on slow hardware
        results = dict(zip(units,
                           _POOL.map(lambda u: run(["systemctl", "is-active", u]),
                                     units)))
        states = {}
        for unit in units:
            rc, out = results[unit]
            states[unit] = out.strip() if rc == 0 else (out.strip() or "inactive")
        return states

    def api_status(self):
        # fan the independent subprocesses out to a thread pool so they all
        # finish at once instead of one after another (was ~4s on QEMU)
        f_uptime = _POOL.submit(run, ["uptime"])
        f_df = _POOL.submit(run, ["df", "-B1", "/"])
        f_temp = _POOL.submit(run, ["vcgencmd", "measure_temp"])
        f_vnc = _POOL.submit(run, ["systemctl", "is-active", "kiosk-vnc"])
        f_vncup = _POOL.submit(vnc_backend_up)
        f_browser = _POOL.submit(browser_running)
        f_printers = _POOL.submit(printer_list)
        f_disp = _POOL.submit(self.display_power_actual)
        f_sysinfo = _POOL.submit(system_display_info)
        mem = {}
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    if k in ("MemTotal", "MemAvailable"):
                        mem[k] = int(v.strip().split()[0]) * 1024
        except OSError:
            pass
        metrics = self.system_metrics()
        # primary IPv4 for the header pill + about page. Prefer the kernel's
        # own routing decision (see _routable_ip); fall back to scanning up
        # interfaces so we still report something when there is no default route.
        ip = _routable_ip()
        if not ip:
            for iface in metrics.get("interfaces", []):
                if not iface.get("up"):
                    continue
                for a in iface.get("addresses", []):
                    addr = a.get("address") or ""
                    if a.get("family") == "inet" and "." in addr \
                       and not addr.startswith(("127.", "169.254.")):
                        ip = addr
                        break
                if ip:
                    break
        services = self._service_states(
            ["ssh", "cups", "lightdm", "kiosk-admin", "kiosk-scheduler"])
        rc, out = f_uptime.result()
        rc2, disk = f_df.result()
        rc3, temp = f_temp.result()
        cpu_temp = temp.strip() if rc3 == 0 and temp.strip() else None
        # representative clock + (where available) instantaneous draw; both may be
        # None on hardware without the backing kernel interface — UI shows n/a.
        cpu_freq = self._cpu_freq_mhz()
        cpu_power = self._rapl_watts()
        vnc = f_vnc.result()[1]
        browser_running_now = f_browser.result()
        printers = f_printers.result()
        display_power = f_disp.result()
        sysinfo = f_sysinfo.result()
        try:
            browser_enabled = bool(load_config().get("kiosk", {}).get("enabled", True))
        except Exception:  # noqa: BLE001
            browser_enabled = True
        try:
            version = str((load_config().get("system") or {}).get("version") or _DEFAULT_VERSION)
        except Exception:  # noqa: BLE001
            version = _DEFAULT_VERSION
        return self._json(200, {
            "uptime": out.strip(),
            "memory_bytes": mem,
            "disk": disk.strip().splitlines()[-1] if rc2 == 0 and disk else "",
            "ip": ip,
            "cpu_temp": cpu_temp,
            "cpu_freq_mhz": cpu_freq,
            "cpu_power_watts": cpu_power,
            "browser_running": browser_running_now,
            "browser_enabled": browser_enabled,
            "vnc_active": vnc.strip() == "active" and f_vncup.result(),
            "display_power": display_power,
            "scheduler": self._scheduler_status(),
            "printers": printers,
            # about-page facts
            "hostname": os.uname().nodename,
            "os_pretty": os_pretty_name(),
            "system": sysinfo,
            # dashboard metrics (Unraid-style status page)
            "metrics": metrics,
            "services": services,
            "version": version,
        })

    def api_kiosk_restart(self):
        # Refresh the Chromium user-stylesheet as root before killing the browser so
        # any page_css change is guaranteed applied on the relaunch (autologin users
        # can't write /usr/local/share/kiosk/ and kiosk-launch.sh can miss it).
        _write_page_css()
        # kill the --kiosk browser (chromium OR thorium); the lightdm session
        # loop relaunches it with the new config. Match thorium too -- Thromium's
        # process name is 'thorium', so a chromium-only pattern misses it.
        rc, out = run(["pkill", "-f", "(chromium|thorium).*--kiosk"])
        time.sleep(1)
        return self._json(200, {"ok": True,
                                "browser_running_after": browser_running()})

    def api_services_set(self):
        """Toggle a service on/off from the dashboard System Status card."""
        body = self._read_json_body()
        name = str(body.get("name") or "")
        action = str(body.get("action") or "")
        if action not in ("start", "stop"):
            return self._json(400, {"error": "action must be 'start' or 'stop'"})
        protected = {"lightdm", "kiosk-admin"}
        allowed = {"ssh", "cups", "kiosk-scheduler", "kiosk-vnc"}
        if name in protected:
            return self._json(400, {
                "error": f"{name} is protected — stopping it would kill the "
                         "admin panel or the display session"})
        if name not in allowed:
            return self._json(400, {"error": "unknown service",
                                   "allowed": sorted(allowed)})
        cmd = action
        if action == "start" and name == "kiosk-vnc":
            # A stuck unit (x11vnc dead, websockify alive) still reports
            # "active", where a plain start is a no-op — restart it instead.
            cur = self._service_states([name])[name]
            if cur in ("active", "activating"):
                cmd = "restart"
        rc, out = run(["systemctl", cmd, name])
        time.sleep(1)
        state = self._service_states([name])[name]
        log(f"service {name} {action} -> {state}")
        return self._json(200 if rc == 0 else 500,
                          {"ok": rc == 0, "name": name, "state": state,
                           "detail": out.strip()[:300]})

    def _proc_cpu_ticks(self):
        """Return {pid: utime+stime in clock ticks} for every process.

        Reads /proc/<pid>/stat directly (stdlib only) so we get a stable
        per-process CPU-time counter to delta over an interval, instead of ps's
        lifetime average which lets short-lived commands spike past 100%.
        """
        ticks = {}
        try:
            names = os.listdir("/proc")
        except OSError:
            return ticks
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            rparen = data.rfind(b")")
            if rparen < 0:
                continue
            # tokens after ") " start at original field 3 (state); utime=14, stime=15
            fields = data[rparen + 2:].split()
            try:
                total = int(fields[11]) + int(fields[12])
            except (IndexError, ValueError):
                continue
            ticks[name] = total
        return ticks

    def api_processes(self):
        """btop-style live process list: top processes by CPU, with MEM%.

        CPU% is measured as a short-interval delta between two /proc samples
        (~1s apart), so transient commands (ps/pgrep/lpstat/...) that the panel
        itself spawns no longer show phantom >100% lifetime averages. Only
        processes present in both samples are included, which naturally drops
        anything too short-lived to measure.
        """
        try:
            clk = float(os.sysconf("SC_CLK_TCK"))
        except (ValueError, OSError, AttributeError):
            clk = 100.0

        t0 = time.monotonic()
        snap1 = self._proc_cpu_ticks()
        time.sleep(1.0)
        snap2 = self._proc_cpu_ticks()
        wall = max(0.05, time.monotonic() - t0)

        # metadata (user/comm/mem) from ps; CPU% comes from the /proc delta above
        rc, out = run(["ps", "-eo", "pid,user,comm,%mem", "--sort=-%mem"])
        by_pid = {}
        if rc == 0:
            for line in out.splitlines()[1:]:
                parts = line.split(None, 3)
                if len(parts) < 4:
                    continue
                pid = parts[0]
                try:
                    mem = float(parts[3])
                except ValueError:
                    continue
                t1 = snap1.get(pid)
                t2 = snap2.get(pid)
                if t1 is None or t2 is None:
                    continue  # couldn't measure CPU delta (transient / new)
                cpu = max(0.0, (t2 - t1) / clk / wall * 100.0)
                by_pid[pid] = {"pid": int(pid), "user": parts[1],
                               "name": parts[2][:28],
                               "cpu": round(cpu, 1), "mem": round(mem, 1)}

        procs = sorted(by_pid.values(), key=lambda p: p["cpu"], reverse=True)[:14]
        return self._json(200, {"procs": procs})

    def api_services(self):
        """Curated systemd services (+ the kiosk browser) with live health,
        role description, restart count and CPU/mem for the Services tab.
        Best-effort: a missing unit or unreadable /proc entry is reported as
        'missing'/'n/a', never an exception."""
        clk = _clk()
        units = ["ssh", "cups", "lightdm", "kiosk-admin",
                 "kiosk-scheduler", "kiosk-vnc"]
        shows = {u: _unit_show(u) for u in units}
        tracked = []
        for u in units:
            pid_s = shows[u].get("MainPID")
            if pid_s and pid_s != "0":
                try:
                    tracked.append(int(pid_s))
                except ValueError:
                    pass
        live = _pid_stats(tracked, clk)

        rows = []
        for u in units:
            info = shows[u]
            pid_s = info.get("MainPID")
            pid = int(pid_s) if pid_s and pid_s != "0" else None
            load = info.get("LoadState") or "unknown"
            active = info.get("ActiveState") or "inactive"
            sub = info.get("SubState") or "dead"
            try:
                nrest = int(info.get("NRestarts") or 0)
            except ValueError:
                nrest = 0
            rows.append({
                "name": u,
                "load": load,
                "active": active,
                "sub": sub,
                "pid": pid,
                "desc": _UNIT_DESC.get(u, ""),
                "nrestarts": nrest,
                "cpu": (live.get(pid) or {}).get("cpu"),
                "mem_mb": (live.get(pid) or {}).get("mem_mb"),
            })

        brow = _browser_row(clk)
        if brow:
            rows.insert(0, brow)          # on-screen app first
        return self._json(200, {"services": rows})

    # ---------- display power + schedule status ----------

    def _xset(self, args):
        env = x_env()
        try:
            p = subprocess.run(["xset"] + args, env=env, capture_output=True,
                               text=True, timeout=15)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except Exception as e:  # noqa: BLE001
            return -1, str(e)

    def display_power_actual(self):
        """'on', 'off', or None. Delegates to the scheduler's reader so status
        stays honest on Pi touchscreens where DPMS reporting lies and the real
        panel state lives in the DRM connector enable flag."""
        try:
            return _KSCH.display_actual()
        except Exception:  # noqa: BLE001
            return None

    def api_display_power(self):
        body = self._read_json_body(limit=1024)
        state = str(body.get("state", "")).lower()
        if state not in ("on", "off"):
            return self._json(400, {"error": "state must be 'on' or 'off'"})
        # Route through the scheduler's blanker (DRM sysfs -> xrandr -> DPMS) so a
        # manual toggle physically blanks/unblanks the panel even on touchscreens
        # that ignore DPMS — the same mechanism scheduled on/off events use.
        try:
            applied = _KSCH.set_display(state)
        except Exception:  # noqa: BLE001
            applied = False
        actual = self.display_power_actual()
        ok = applied and actual == state
        return self._json(200 if ok else 500, {
            "ok": ok, "requested": state, "actual": actual,
            "detail": ("blanked/restored via DRM+xrandr+DPMS" if applied
                       else "blanker did not accept request")})

    def _scheduler_status(self):
        try:
            with open("/run/kiosk-scheduler-status.json") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return None

    def api_schedule_status(self):
        cfg = load_config()
        sched = cfg.get("schedule", {}) or {}
        return self._json(200, {
            "config": sched,
            "scheduler": self._scheduler_status(),
            "display_power": self.display_power_actual(),
        })

    # ---------- boot image (splash screen) ----------

    def serve_boot_image(self):
        cfg = load_config()
        name = str((cfg.get("kiosk", {}) or {}).get("boot_image") or "")
        if not re.fullmatch(r"boot-image\.(png|jpg)", name):
            return self._json(404, {"error": "no boot image configured"})
        fp = os.path.join(WEB_ROOT, name)
        if not os.path.isfile(fp):
            return self._json(404, {"error": "boot image file missing"})
        ctype = "image/png" if name.endswith(".png") else "image/jpeg"
        with open(fp, "rb") as f:
            data = f.read()
        self._send(200, data, ctype=ctype)

    def serve_splash(self):
        q = parse_qs(urlparse(self.path).query)
        target = (q.get("url") or [""])[0]
        # Validate strictly and escape for embedding in a JS string literal:
        # reject characters that could break out of the quoted string or
        # terminate the surrounding <script> block. Real URLs never contain
        # these raw -- they are percent-encoded.
        _BAD = ('"', "'", "<", ">", "`", "\\")
        if not isinstance(target, str) \
           or not re.match(r"^(https?|file)://", target) \
           or any(c in target for c in _BAD) \
           or re.search(r"\s", target):
            return self._json(400, {"error": "missing/invalid url parameter"})
        # JSON-escape whatever remains (control chars etc.) so the value is
        # inert inside a double-quoted JS string in every template below.
        target = json.dumps(target)[1:-1]
        cfg = load_config()
        kiosk = cfg.get("kiosk", {}) or {}
        name = str(kiosk.get("boot_image") or "")
        wait_ms = 10000
        try:
            wait_ms = max(2000, min(60000,
                                    int(kiosk.get("splash_wait_ms") or 10000)))
        except (TypeError, ValueError):
            pass

        if re.fullmatch(r"boot-image\.(png|jpg)", name) \
           and os.path.isfile(os.path.join(WEB_ROOT, name)):
            # Custom uploaded boot image takes priority.
            html = (SPLASH_TEMPLATE.replace("__URL__", target)
                                    .replace("__WAIT_MS__", str(wait_ms))
                                    .replace("__IMG__", "/boot-image"))
        elif kiosk.get("splash_enabled", False):
            # Built-in splash screen (design A).
            host = socket.gethostname() or "kiosk"
            try:
                version = selfupdate_installed_version()
            except Exception:  # noqa: BLE001
                version = _DEFAULT_VERSION
            html = (SPLASH_DEFAULT_TEMPLATE.replace("__URL__", target)
                                            .replace("__WAIT_MS__", str(wait_ms))
                                            .replace("__HOSTNAME__", host)
                                            .replace("__VERSION__", str(version)))
        else:
            # Splash disabled — hand straight over to the kiosk page.
            html = ('<!doctype html><meta charset="utf-8">'
                    '<script>window.location.replace(\"%s\");</script>' % target)
        self._send(200, html.encode(), ctype="text/html")

    def api_boot_image_upload(self):
        """Raw-body upload (Content-Type image/png or image/jpeg), max 5 MiB."""
        ctype = (self.headers.get("Content-Type") or "") \
                .split(";")[0].strip().lower()
        if ctype not in ("image/png", "image/jpeg"):
            return self._json(400, {"error": "upload a PNG or JPEG image"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 5 * 1024 * 1024:
            return self._json(400, {"error": "image must be 1 B .. 5 MiB"})
        data = self.rfile.read(length)
        ext = None
        if ctype == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n":
            ext = "png"
        elif ctype == "image/jpeg" and data[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        else:
            return self._json(400,
                              {"error": "file does not match the declared type"})

        cfg = load_config()
        old = str((cfg.get("kiosk", {}) or {}).get("boot_image") or "")
        new_name = f"boot-image.{ext}"
        with open(os.path.join(WEB_ROOT, new_name), "wb") as f:
            f.write(data)
        if old and old != new_name \
           and re.fullmatch(r"boot-image\.(png|jpg)", old):
            try:
                os.unlink(os.path.join(WEB_ROOT, old))
            except OSError:
                pass

        kiosk = cfg.get("kiosk", {}) or {}
        kiosk["boot_image"] = new_name
        cfg["kiosk"] = kiosk
        save_config(cfg)

        # keep the lightdm greeter background pointing at the current file
        self._update_lightdm_background(new_name)
        log(f"boot image updated: {new_name} ({length} bytes)")
        return self._json(200, {"ok": True, "file": new_name,
                                "bytes": length})

    @staticmethod
    def _update_lightdm_background(name):
        conf = "/etc/lightdm/lightdm.conf.d/10-kiosk.conf"
        try:
            with open(conf) as f:
                text = f.read()
            line = f"background={WEB_ROOT}/{name}"
            if re.search(r"^background=.*$", text, flags=re.M):
                text = re.sub(r"^background=.*$", line, text,
                              count=1, flags=re.M)
            else:
                text += "\n" + line + "\n"
            with open(conf, "w") as f:
                f.write(text)
        except OSError:
            pass

    # ---------- system power ----------

    def api_system_reboot(self):
        rc, out = run(["systemctl", "reboot"])
        return self._json(200 if rc == 0 else 500,
                          {"ok": rc == 0, "detail": out.strip()})

    def api_system_shutdown(self):
        rc, out = run(["systemctl", "power-off"])
        return self._json(200 if rc == 0 else 500,
                          {"ok": rc == 0, "detail": out.strip()})

    # ---------- screen sharing (noVNC + screenshot) ----------

    def _serve_novnc(self, rel):
        """Serve noVNC client files under /novnc/ (auth-gated by do_GET)."""
        if not rel or rel.startswith("/"):
            return self._json(400, {"error": "bad path"})
        root = os.path.realpath(NOVNC_ROOT)
        fp = os.path.realpath(os.path.join(root, unquote(rel)))
        if fp != root and not fp.startswith(root + os.sep):
            return self._json(403, {"error": "forbidden"})
        if not os.path.isfile(fp):
            return self._json(404, {"error": "not found (is noVNC installed?)"})
        with open(fp, "rb") as f:
            data = f.read()
        ext = os.path.splitext(fp)[1]
        self._send(200, data,
                   ctype=_NOVNC_TYPES.get(ext, "application/octet-stream"))

    # ---------- noVNC optional view password ----------

    def api_vnc_status(self):
        tok_path = "/etc/kiosk/vnc.token"
        gated = os.path.isfile(tok_path) and os.path.getsize(tok_path) > 0
        token = ""
        if gated:
            try:
                with open(tok_path) as f:
                    token = f.read().strip()
            except OSError:
                token = ""
        return self._json(200, {"gated": gated, "token": token})

    def api_vnc_token_set(self):
        body = self._read_json_body()
        token = body.get("token")
        if token is not None and not isinstance(token, str):
            return self._json(400, {"error": "token must be a string"})
        tok_path = "/etc/kiosk/vnc.token"
        try:
            os.makedirs("/etc/kiosk", exist_ok=True)
            if token is None or token.strip() == "":
                # blank -> open viewer (drop the gate)
                try:
                    os.remove(tok_path)
                except FileNotFoundError:
                    pass
                gated = False
            else:
                with open(tok_path, "w") as f:
                    f.write(token.strip() + "\n")
                try:
                    os.chmod(tok_path, 0o600)
                except OSError:
                    pass
                gated = True
        except OSError as e:
            return self._json(500, {"error": f"could not write token: {e}"})
        # apply; a brief VNC blip is acceptable when changing the view password
        subprocess.call(["systemctl", "restart", "kiosk-vnc"])
        return self._json(200, {"ok": True, "gated": gated})

    def api_screenshot(self):
        env = x_env()
        shot = "/tmp/kiosk-shot.png"
        rc, out = run(["scrot", "-o", shot], env=env)
        if rc != 0 or not os.path.isfile(shot):
            return self._json(503,
                              {"error": "screenshot failed (no X session?)",
                               "detail": out.strip()})
        with open(shot, "rb") as f:
            data = f.read()
        self._send(200, data, ctype="image/png")

    # ---------- updates (background apt) ----------

    def _start_apt(self, kind, cmd):
        with _UPDATES["lock"]:
            if _UPDATES["state"] == "running":
                return self._json(409,
                                  {"error": "an update operation is already running"})
        threading.Thread(target=_run_apt_bg, args=(kind, cmd),
                         daemon=True).start()
        log(f"updates: started '{kind}'")
        return self._json(200, {"ok": True, "state": "running"})

    def api_updates_status(self):
        with _UPDATES["lock"]:
            state = _UPDATES["state"]
            current = _UPDATES["current"]
            tail = list(_UPDATES["log"])[-150:]
        upgradable = []
        kick_update = False
        if state in ("done", "idle"):
            try:
                upgradable = upgradable_packages()
            except Exception:  # noqa: BLE001
                pass
            # Self-heal: on a fresh boot the apt lists may be stale or empty,
            # which would misleadingly report "no updates". Kick off one
            # background `apt-get update` so this tab reflects reality.
            with _UPDATES["lock"]:
                if not _UPDATES.get("lists_updated") \
                        and not _UPDATES.get("update_kicked"):
                    _UPDATES["update_kicked"] = True
                    kick_update = True
        if kick_update:
            threading.Thread(target=_run_apt_bg,
                             args=("update", ["apt-get", "update"]),
                             daemon=True).start()
        return self._json(200, {
            "state": state,
            "current": current,
            "log_tail": tail,
            "upgradable_count": len(upgradable),
            "upgradable": upgradable[:50],
            "reboot_required": os.path.exists("/var/run/reboot-required"),
        })

    def api_browser_status(self):
        res = {"available": False, "installed": None, "latest": None}
        try:
            res = browser_check()
        except Exception:  # noqa: BLE001
            pass
        with _BROWSER_UPD["lock"]:
            st = _BROWSER_UPD["state"]
            cur = _BROWSER_UPD["current"]
            tail = list(_BROWSER_UPD["log"])[-150:]
            pct = _BROWSER_UPD.get("pct", 0)
            phase = _BROWSER_UPD.get("phase", "")
        return self._json(200, {"state": st, "current": cur,
                               "available": res["available"],
                               "installed": res["installed"],
                               "latest": res["latest"],
                               "pct": pct, "phase": phase,
                               "log_tail": tail})

    def _start_browser_install(self):
        with _BROWSER_UPD["lock"]:
            if _BROWSER_UPD["state"] == "running":
                return self._json(409,
                                  {"error": "a browser update is already running"})
        threading.Thread(target=browser_install, daemon=True).start()
        log("browser: started install")
        return self._json(200, {"ok": True, "state": "running"})

    # ---------- github self-update ----------

    def _start_selfupdate(self, kind):
        with _SELFUPDATE["lock"]:
            if _SELFUPDATE["state"] == "running":
                return self._json(409,
                                  {"error": "a kiosk update is already running"})
            _SELFUPDATE.update(state="running", current=kind)
        target = selfupdate_check if kind == "check" else selfupdate_apply
        threading.Thread(target=target, daemon=True).start()
        log(f"selfupdate: started '{kind}'")
        return self._json(200, {"ok": True, "state": "running"})

    def api_selfupdate_status(self):
        with _SELFUPDATE["lock"]:
            state = _SELFUPDATE["state"]
            current = _SELFUPDATE["current"]
            installed = _SELFUPDATE["installed_version"]
            latest = _SELFUPDATE["latest_version"]
            changelog = _SELFUPDATE["changelog"]
            stage = _SELFUPDATE.get("stage")
            progress = _SELFUPDATE.get("progress", [0, 0])
            tail = list(_SELFUPDATE["log"])[-200:]
        # when no check/apply has run yet (e.g. right after a restart), report the
        # real installed version from config so the UI is never blank
        if not installed:
            try:
                installed = selfupdate_installed_version()
            except Exception:  # noqa: BLE001
                installed = None
        release_avail = bool(latest) and _norm_ver(latest) > _norm_ver(installed or "0")
        ahead = _SELFUPDATE.get("commits_ahead")
        if not ahead:
            ahead = commits_ahead(self._commit_hash()) or []
        # Stable channel is version-gated here too (mirrors selfupdate_check()):
        # a status poll must not flag updates available when the declared version
        # has not advanced, even if main has new commits. Drift/release still count.
        if _su_channel() == "stable":
            pill = github_latest_version() or ""
            if not (pill and _norm_ver(pill) > _norm_ver(installed or "0")):
                ahead = []
        avail = bool(ahead) or release_avail
        return self._json(200, {
            "state": state,
            "current": current,
            "installed_version": installed,
            "latest_version": latest,
            "available": avail,
            "commits_ahead": ahead[:12],
            "changelog": changelog,
            "installed_commit": self._commit_hash(),
            "installed_commit_url": (self._commit_hash()
                and (GITHUB_API.replace("api.github.com/repos/", "github.com/") + "/commit/" + self._commit_hash())) or None,
            "stage": stage,
            "progress": progress,
            "log_tail": tail,
            "rate_limited": bool(_SELFUPDATE.get("rate_limited")),
            "notice": _SELFUPDATE.get("notice"),
            "last_check": _SELFUPDATE.get("last_check"),
            "next_check": _SELFUPDATE.get("next_check"),
            "last_result": _SELFUPDATE.get("last_result"),
        })

    def api_selfupdate_commits(self):
        return self._json(200, {"commits": github_commits()})

    def api_selfupdate_token_get(self):
        """Report whether a GitHub token is configured (never returns it)."""
        return self._json(200, {"has_token": _gh_token_status()})

    def api_selfupdate_token_set(self):
        """Set or clear the persisted GitHub token. Body: {"token": "..."}.
        An empty/blank token removes the file (clear). Auth required."""
        body = self._read_json_body()
        tok = str(body.get("token", "") if isinstance(body, dict) else "").strip()
        if not tok:
            # clear: drop the persisted file if present
            try:
                os.remove(_GH_TOKEN_PATH)
            except OSError:
                pass
            return self._json(200, {"ok": True, "has_token": False})
        if len(tok) < 10 or any(c not in
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_." 
                for c in tok):
            return self._json(400, {"error": "invalid token format"})
        ok = _gh_token_write(tok)
        if not ok:
            return self._json(500, {"error": "could not write token to disk"})
        log("selfupdate: github token set")
        return self._json(200, {"ok": True, "has_token": True})

    def api_selfupdate_channel_get(self):
        """Current self-update channel (stable/beta) for the UI."""
        return self._json(200, _su_channel_info())

    def api_selfupdate_channel_set(self):
        """Set the self-update channel. Body: {"channel": "stable"|"beta"}.
        Persisted in config.json so it survives restarts."""
        body = self._read_json_body()
        ch = str(body.get("channel", "") if isinstance(body, dict) else "").strip().lower()
        if ch not in ("stable", "beta"):
            return self._json(400, {"error": "channel must be 'stable' or 'beta'"})
        try:
            cfg = load_config()
            sec = cfg.get("selfupdate")
            if not isinstance(sec, dict):
                sec = {}
                cfg["selfupdate"] = sec
            sec["channel"] = ch
            save_config(cfg)
            log("selfupdate: channel -> %s" % ch)
            return self._json(200, {"ok": True, **_su_channel_info()})
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": "could not save channel: %s" % e})

    # ---------- logs viewer ----------

    def api_logs(self):
        q = urlparse(self.path).query
        params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
        unit = unquote(params.get("unit", "kiosk-admin"))
        if not re.fullmatch(r"[A-Za-z0-9@._:-]{1,64}", unit):
            return self._json(400, {"error": "invalid unit name"})
        try:
            lines = max(10, min(2000, int(params.get("lines", 200))))
        except ValueError:
            lines = 200
        rc, out = run(["journalctl", "-u", unit, f"-n{lines}", "--no-pager"])
        if rc != 0:
            return self._json(500,
                              {"error": "journalctl failed",
                               "detail": out.strip()})
        return self._json(200, {"unit": unit, "log": out.rstrip("\n")})

    # ---------- time & date ----------

    def _time_info(self):
        tz = ""
        try:
            with open("/etc/timezone") as f:
                tz = f.read().strip()
        except OSError:
            pass
        rc, out = run(["timedatectl"])
        ntp = "unknown"
        if rc == 0:
            m = re.search(r"NTP service:\s*(\S+)", out)
            if m:
                ntp = {"active": "on", "inactive": "off",
                       "n/a": "unavailable"}.get(m.group(1), m.group(1))
        return {"now": time.strftime("%Y-%m-%d %H:%M:%S"),
                "timezone": tz, "ntp": ntp}

    def api_time_get(self):
        zones = []
        base = "/usr/share/zoneinfo"
        for region in ("Europe", "America", "Asia", "Australia"):
            d = os.path.join(base, region)
            if os.path.isdir(d):
                try:
                    zones += [f"{region}/{z}" for z in sorted(os.listdir(d))
                              if "/" not in z]
                except OSError:
                    pass
        return self._json(200, {**self._time_info(), "zones": zones})

    def api_time_set(self):
        body = self._read_json_body()
        tz = str(body.get("timezone", ""))
        if not re.fullmatch(r"[A-Za-z_]+/[A-Za-z_+-]+(/[A-Za-z_+-]+)?", tz):
            return self._json(400, {"error": "invalid timezone (Region/City)"})
        rc, out = run(["timedatectl", "set-timezone", tz])
        if rc != 0:
            return self._json(500,
                              {"error": "failed to set timezone",
                               "detail": out.strip()})
        log(f"timezone set to {tz}")
        return self._json(200, {"ok": True, **self._time_info()})

    def api_time_sync(self):
        rc, out = run(["timedatectl", "set-ntp", "true"])
        if rc == 0:
            time.sleep(1)  # give systemd-timesyncd a moment to sync
        return self._json(200 if rc == 0 else 500,
                          {"ok": rc == 0, **self._time_info(),
                           "detail": out.strip()})

    # ---------- ssh toggle ----------

    def api_ssh_state(self):
        rc1, enabled = run(["systemctl", "is-enabled", "ssh"])
        rc2, active = run(["systemctl", "is-active", "ssh"])
        return self._json(200, {
            "enabled": enabled.strip() == "enabled",
            "active": active.strip() == "active",
        })

    def api_ssh_set(self):
        body = self._read_json_body()
        want = bool(body.get("enabled"))
        if want:
            rc1, o1 = run(["systemctl", "enable", "ssh"])
            rc2, o2 = run(["systemctl", "start", "ssh"])
        else:
            rc1, o1 = run(["systemctl", "disable", "ssh"])
            rc2, o2 = run(["systemctl", "stop", "ssh"])
        ok = rc1 == 0 and rc2 == 0
        log(f"sshd {'enabled' if want else 'disabled'}")
        return self._json(200 if ok else 500,
                          {"ok": ok, "detail": (o1 + o2).strip()})

    # ---------- config backup / restore ----------

    def api_config_download(self):
        cfg = load_config()
        # never export secrets (token/password hash/salt) even if present
        self._send(200, json.dumps(_redact_secrets(cfg), indent=2), ctype="application/json",
                   headers={"Content-Disposition":
                            'attachment; filename="kiosk-config.json"'})

    def api_config_upload(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            return self._json(400, {"error": "config too large"})
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "invalid JSON"})
        allowed = {"kiosk", "display", "system", "auth", "printers",
                   "schedule", "updates"}
        if not isinstance(data, dict) or not set(data) <= allowed:
            return self._json(
                400,
                {"error": f"unknown config sections (allowed: {sorted(allowed)})"})
        # never import secrets back into config.json
        save_config(_redact_secrets(data))
        log("config restored from upload")
        return self._json(200, {"ok": True})

    # ---------- display outputs (multi-monitor) ----------

    def api_outputs(self):
        env = x_env()
        rc, out = run(["xrandr", "--query"], env=env)
        if rc != 0:
            return self._json(503, {"error": "no active X session"})
        cfg = load_config()
        return self._json(200, {
            "outputs": parse_xrandr(out),
            "configured": (cfg.get("display") or {}).get("outputs"),
        })

    # ---------- websocket terminal ----------

    def ws_terminal(self):
        """Interactive bash over WebSocket. Auth via the session cookie."""
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        q = urlparse(self.path).query
        params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
        try:
            cols = max(20, min(500, int(params.get("cols", 100))))
            rows = max(5, min(200, int(params.get("rows", 30))))
        except ValueError:
            cols, rows = 100, 30

        if not ws_handshake(self):
            return self._json(400, {"error": "not a websocket upgrade"})
        self.close_connection = True

        master, slave = os.openpty()
        env = dict(os.environ, TERM="xterm-256color",
                   COLUMNS=str(cols), LINES=str(rows))
        pid = os.fork()
        if pid == 0:
            # child: become a session leader with the pty as controlling tty,
            # so bash gets real job control (no "cannot set terminal process
            # group" / "no job control in this shell" warnings)
            try:
                os.setsid()
                os.dup2(slave, 0)
                os.dup2(slave, 1)
                os.dup2(slave, 2)
                if slave > 2:
                    os.close(slave)
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            except OSError:
                os._exit(127)
            os.execvpe("bash", ["bash", "--login"], env=env)
        os.close(slave)

        sock = self.connection
        stop = threading.Event()
        ws_lock = threading.Lock()  # serialize writes from both threads
        log(f"ws terminal session from {self.address_string()} "
            f"(pid={pid}, {cols}x{rows})")

        def pty_to_ws():
            while not stop.is_set():
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                try:
                    with ws_lock:
                        ws_write_frame(sock, data)
                except OSError:
                    break

        t = threading.Thread(target=pty_to_ws, daemon=True)
        t.start()

        try:
            while True:
                try:
                    opcode, payload = ws_read_frame(sock)
                except ConnectionError as e:  # oversized frame etc.
                    log(f"ws terminal: {e}")
                    break
                if opcode is None or opcode == 0x8:  # EOF or close frame
                    break
                if opcode == 0x9:  # ping -> pong
                    with ws_lock:
                        ws_write_frame(sock, payload, opcode=0xA)
                    continue
                if opcode in (0x1, 0x2):
                    text = payload.decode("utf-8", "replace")
                    try:
                        msg = json.loads(text)
                        if isinstance(msg, dict) and \
                                isinstance(msg.get("resize"), list) and \
                                len(msg["resize"]) == 2:
                            r, c = int(msg["resize"][0]), int(msg["resize"][1])
                            fcntl.ioctl(master, fcntl.TIOCSWINSZ,
                                        struct.pack("HHHH", r, c, 0, 0))
                            continue
                    except (ValueError, TypeError):
                        pass
                    try:
                        os.write(master, payload)
                    except OSError:
                        break
        finally:
            stop.set()
            t.join(timeout=2)
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(15):
                done_pid, _ = os.waitpid(pid, os.WNOHANG)
                if done_pid == pid:
                    break
                time.sleep(0.2)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.close(master)
            except OSError:
                pass
        log(f"ws terminal session closed (pid={pid})")

    # ---------- network (NetworkManager) ----------

    def api_network_overview(self):
        try:
            data = net_overview()
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": f"nmcli failed: {e!r}"})
        data["wifi_saved"] = wifi_saved()
        return self._json(200, data)

    def api_wifi_scan(self):
        try:
            nets = wifi_scan()
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": f"scan failed: {e!r}"})
        if not nets and _wifi_device() is None:
            return self._json(200, {"networks": [], "note":
                "no Wi-Fi adapter detected on this machine"})
        return self._json(200, {"networks": nets})

    def api_wifi_connect(self):
        body = self._read_json_body()
        ssid = (body.get("ssid") or "").strip()
        password = body.get("password") or ""
        if not re.fullmatch(r"[\x20-\x7e]{1,32}", ssid):
            raise ValueError("invalid SSID")
        rc, out = wifi_connect(ssid, password)
        return self._json(200, {"ok": rc == 0,
                                "detail": out.strip() or ("connected"
                                                          if rc == 0 else "failed")})

    def api_wifi_disconnect(self):
        body = self._read_json_body()
        ssid = (body.get("ssid") or "").strip()
        if not re.fullmatch(r"[\x20-\x7e]{1,32}", ssid):
            raise ValueError("invalid SSID")
        rc, out = wifi_disconnect(ssid)
        return self._json(200, {"ok": rc == 0,
                                "detail": out.strip() or ("disconnected"
                                                          if rc == 0 else "failed")})

    def api_ethernet_get(self):
        try:
            data = eth_current()
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"error": f"nmcli failed: {e!r}"})
        return self._json(200, data)

    def api_ethernet_set(self):
        body = self._read_json_body()
        mode = (body.get("mode") or "dhcp").strip().lower()
        address = (body.get("address") or "").strip()
        netmask = (body.get("netmask") or "").strip()
        gateway = (body.get("gateway") or "").strip()
        dns_raw = body.get("dns") or []
        if isinstance(dns_raw, str):
            dns_raw = [d.strip() for d in re.split(r"[,\s]+", dns_raw) if d.strip()]
        dns = [d for d in dns_raw[:4] if _valid_ip(d)]
        if mode == "static":
            if not _valid_ip(address):
                raise ValueError("invalid static IP address")
            if gateway and not _valid_ip(gateway):
                raise ValueError("invalid gateway address")
        try:
            result = eth_apply(mode, address=address, netmask=netmask,
                               gateway=gateway, dns=dns)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        return self._json(200, result)

    def api_printers_list(self):
        return self._json(200, printer_list())

    def api_printer_add(self):
        body = self._read_json_body()
        name = str(body.get("name", ""))
        uri = str(body.get("uri", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name):
            return self._json(400, {"error": "invalid printer name"})
        if not re.match(r"^[a-z][a-z0-9+.-]*://\S+$", uri):
            return self._json(400, {"error": "invalid printer URI (e.g. ipp://host:631/printers/HP)"})
        rc, out = run(["lpadmin", "-E", "-p", name, "-v", uri, "-m", "everywhere"])
        if rc != 0:
            return self._json(500, {"error": "lpadmin failed", "detail": out.strip()})
        # CUPS may leave the queue disabled (e.g. PPD fetch from an unreachable
        # host). Re-enable until lpstat shows it accepting jobs.
        status_out = ""
        for _ in range(6):
            time.sleep(1.5)
            rc2, status_out = run(["lpstat", "-p", name])
            if "disabled" not in status_out:
                break
            run(["lpadmin", "-p", name, "-E"])
        cfg = load_config()
        printers = [p for p in cfg.get("printers", []) if p.get("name") != name]
        printers.append({"name": name, "uri": uri})
        cfg["printers"] = printers
        save_config(cfg)
        return self._json(200, {"ok": True, "detail": out.strip(),
                                "status": status_out.strip()})

    def api_printer_test(self):
        body = self._read_json_body()
        name = str(body.get("name", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name):
            return self._json(400, {"error": "invalid printer name"})
        # Fail fast when CUPS already knows the destination is unreachable.
        # Avoids the 'online but won't print' 75s hang and tells the user why.
        unr = printer_unreachable_reason(name)
        if unr:
            return self._json(500, {"ok": False, "result": unr,
                                    "detail": "job not sent"})
        # Build a pretty, coloured test page that also shows this printer's
        # configuration. Render it to a PDF via headless Chromium (colour-accurate)
        # and print that; fall back to printing the HTML directly if Chromium is
        # unavailable for any reason.
        cfg = printer_config(name)
        html = render_test_page_html(cfg)
        pdf_path = "/tmp/kiosk-testpage.pdf"
        src_path = pdf_path if _render_test_pdf(html, pdf_path) else None
        if src_path is None:
            try:
                with open("/tmp/kiosk-testpage.html", "w", encoding="utf-8") as f:
                    f.write(html)
                src_path = "/tmp/kiosk-testpage.html"
            except Exception:  # noqa: BLE001
                pass
        if not src_path:
            return self._json(500, {"ok": False, "detail": "could not render test page"})
        # CUPS auto-detects the filter by file extension (PDF or HTML), so no
        # explicit -f/-M flag is needed -- and a wrong one makes lp error out.
        cmd = ["lp", "-d", name, src_path]
        rc, out = run(cmd)
        if rc != 0:
            return self._json(500, {"ok": False, "detail": out.strip()})
        m = re.search(r"request id is (\S+)", out)
        job_id = m.group(1) if m else None
        # Wait for the actual outcome — a job CUPS accepted can still fail in
        # the backend (bad SMB share, offline printer, ...). The UI shows a
        # spinner meanwhile; this call blocks only its own thread.
        ok, result = wait_for_print_job(name, job_id or "")
        return self._json(200 if ok else 500,
                          {"ok": ok, "job": job_id, "result": result,
                           "detail": out.strip()})

    def api_password_change(self):
        body = self._read_json_body()
        cur, new = str(body.get("current", "")), str(body.get("new", ""))
        if len(new) < 4 or len(new) > 256:
            return self._json(400, {"error": "new password must be 4..256 chars"})
        cfg = load_config()
        if not check_password(cfg, cur):
            return self._json(401, {"error": "current password wrong"})
        salt = secrets.token_hex(8)
        cfg["auth"] = {"password_hash": hash_password(new, salt), "salt": salt}
        save_config(cfg)
        log("admin password changed")
        return self._json(200, {"ok": True})


# ---------------------------------------------------------------------------
# GitHub auto-update scheduler (Kiosk Software section of the Updates tab).
# A background thread reads config.json fresh each tick and can optionally apply
# new commits automatically. It reuses selfupdate_check()/selfupdate_apply()
# under the existing _SELFUPDATE lock, so it never overlaps a manual update in
# progress and needs no HTTP/auth round-trips of its own.
# ---------------------------------------------------------------------------
_AUTO_INTERVAL_MIN = 15     # clamped lower bound for interval_minutes (min)
_AUTO_INTERVAL_MAX = 1440   # clamped upper bound (24h) in minutes
_AUTO_TICK_SECONDS = 60     # poll cadence so interval changes take effect fast

def _autoupdate_tick():
    """One scheduler tick: check for new commits, optionally install them.
    Reads config fresh every tick so edits to the Updates tab take effect within
    ~1 s. Skips entirely when auto_update is off or a self-update is already
    running (manual or automated). Never raises -- a failed check/apply must not
    kill the daemon thread."""
    try:
        cfg = load_config()
    except Exception as e:  # noqa: BLE001
        log(f"autoupdate: config read failed: {e!r}")
        return
    upd = cfg.get("updates") or {}
    if not upd.get("auto_update"):
        return
    auto_install = bool(upd.get("auto_install"))
    try:
        iv = int(upd.get("interval_minutes", 0) or 0)
    except (TypeError, ValueError):
        iv = 360
    if not (1 <= iv <= 1440):
        iv = 360
    # Record the schedule so the Updates tab can show next/last check + result.
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc)
    with _SELFUPDATE["lock"]:
        _SELFUPDATE["next_check"] = (now + _dt.timedelta(minutes=iv)).isoformat()
        _SELFUPDATE["last_result"] = "checking\u2026"
    # never run two self-updates at once (a manual check/update may be running)
    with _SELFUPDATE["lock"]:
        busy = _SELFUPDATE["state"] == "running"
    if busy:
        return
    try:
        res = selfupdate_check()
    except Exception as e:  # noqa: BLE001
        log(f"autoupdate: check failed: {e!r}")
        with _SELFUPDATE["lock"]:
            _SELFUPDATE["last_result"] = "check failed"
        return
    with _SELFUPDATE["lock"]:
        if res.get("unreachable"):
            _SELFUPDATE["last_result"] = "github unreachable"
        elif res.get("available"):
            _SELFUPDATE["last_result"] = ("updates available \u2014 auto-installed" if auto_install
                                          else "updates available")
        else:
            _SELFUPDATE["last_result"] = "no updates"
    if not (isinstance(res, dict) and res.get("available") and auto_install):
        return
    with _SELFUPDATE["lock"]:
        busy = _SELFUPDATE["state"] == "running"
    if busy:
        return
    try:
        selfupdate_apply()
    except Exception as e:  # noqa: BLE001
        log(f"autoupdate: apply failed: {e!r}")

def _autoupdate_loop():
    """Background loop. Sleeps between ticks so a changed interval_minutes takes
    effect within ~1 s instead of waiting up to the old interval."""
    while True:
        time.sleep(_AUTO_TICK_SECONDS)
        try:
            _autoupdate_tick()
        except Exception as e:  # noqa: BLE001
            log(f"autoupdate: loop error: {e!r}")

def main():
    if not os.path.isfile(CONFIG_PATH):
        print(f"missing {CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)
    # Self-heal: a stripped exec bit on kiosk-launch.sh (from a self-update that
    # downloaded it as 0644) makes the LightDM session fail with a black screen.
    # Re-assert launcher exec bits on every startup, right after an update's own
    # service restart too, so this never leaves the browser unable to launch.
    ensure_launcher_exec_bits()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(f"listening on 0.0.0.0:{PORT}")
    # Start the GitHub auto-update loop in the background. It is inert until the
    # Updates tab enables `auto_update`, so it adds no overhead when unused.
    threading.Thread(target=_autoupdate_loop, name="kiosk-autoupdate",
                     daemon=True).start()
    log("auto-update scheduler started")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
