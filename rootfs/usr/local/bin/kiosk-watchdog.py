#!/usr/bin/env python3
"""Kiosk crash-guard watchdog (oneshot, run by kiosk-watchdog.timer).

Keeps an unattended kiosk alive without a human watching it:

  1. Probe a set of critical health signals every cycle.
  2. Restart whatever is down.
  3. After THRESHOLD consecutive unhealthy cycles with no recovery, reboot the
     whole machine as a last resort -- but never in a tight loop (a COOLDOWN
     gates how often a reboot can fire).

Why not just systemd `Restart=always`? That only restarts a process that
*exits*. A hung-but-alive service (panel reachable on TCP but no HTTP response,
or a black-screened browser) slips past it. This watchdog probes actual
behaviour instead.

Health signals:
  * web-panel    GET http://127.0.0.1:8080/api/status -> HTTP 200 + JSON
                 (kiosk-admin; a hung panel = no remote management at all)
  * ssh          OpenSSH server active (box stays remotely manageable)
  * scheduler    kiosk-scheduler active (display schedule + reboot daemon)
  * browser      a --kiosk chromium/thorium process running (the on-screen app)

State persists in /var/lib/kiosk/watchdog-state.json so the failure counter and
last-reboot time survive between timer ticks and reboots.

Config via env (set in kiosk-watchdog.service), all optional:
  KIOSK_WATCHDOG_INTERVAL   seconds between checks            (default 20)
  KIOSK_WATCHDOG_THRESHOLD  consecutive cycles before reboot  (default 3)
  KIOSK_WATCHDOG_COOLDOWN   min seconds between reboots       (default 900)
  KIOSK_WATCHDOG_STARTUP    grace seconds after boot to ignore churn (default 120)
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request

STATE_DIR = "/var/lib/kiosk"
STATE_FILE = os.path.join(STATE_DIR, "watchdog-state.json")
LOG_FILE = os.path.join(STATE_DIR, "watchdog.log")

INTERVAL = int(os.environ.get("KIOSK_WATCHDOG_INTERVAL", "20"))
THRESHOLD = int(os.environ.get("KIOSK_WATCHDOG_THRESHOLD", "3"))
COOLDOWN = int(os.environ.get("KIOSK_WATCHDOG_COOLDOWN", "900"))
STARTUP_GRACE = int(os.environ.get("KIOSK_WATCHDOG_STARTUP", "120"))

WEB_HEALTH_URL = "http://127.0.0.1:8080/api/status"
BROWSER_PGREP = r"(chromium|thorium).*--kiosk"


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    line = "[%s] kiosk-watchdog: %s" % (_now(), msg)
    print(line, flush=True)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {"failures": 0, "last_reboot": None, "reason": None}


def save_state(state):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:  # noqa: BLE001
        log("warn: could not persist state %r" % (e,))


def system_uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:  # noqa: BLE001
        return 0.0


def systemctl(args, unit):
    try:
        p = subprocess.run(["systemctl"] + args + [unit], capture_output=True,
                           text=True, timeout=30)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return 127, str(e)


def unit_exists(unit):
    rc, _ = systemctl(["has-unit"], unit)
    return rc == 0


def check_web_panel():
    """Return (status, detail). status in {ok, down}."""
    try:
        req = urllib.request.Request(WEB_HEALTH_URL, method="GET")
        with urllib.request.urlopen(req, timeout=6) as r:
            body = r.read().decode("utf-8", "replace")
            if r.status == 200 and body.lstrip().startswith("{"):
                return ("ok", "http 200 + JSON")
            return ("down", "HTTP %s" % r.status)
    except urllib.error.HTTPError as e:
        return ("down", "HTTP %s" % e.code)
    except Exception as e:  # noqa: BLE001
        return ("down", "%s: %s" % (type(e).__name__, e))


def check_unit(unit):
    if not unit_exists(unit):
        return ("skip", "unit not installed")
    rc, out = systemctl(["is-active"], unit)
    state = out.strip() if rc == 0 else ""
    if state == "active":
        return ("ok", "active")
    return ("down", state or "inactive")


def check_browser():
    last = "no --kiosk browser process"
    for attempt in range(3):
        try:
            p = subprocess.run(["pgrep", "-f", BROWSER_PGREP], capture_output=True,
                               text=True, timeout=10)
            if (p.stdout or "").strip():
                return ("ok", "pid %s" % (p.stdout.strip().replace("\n", ",")))
        except Exception as e:  # noqa: BLE001
            last = "pgrep failed %r" % (e,)
        if attempt < 2:
            # Retry briefly: kiosk-idle may be mid-relaunch after a crash or a
            # CDP-unreachable fallback -- don't count that as a hung browser.
            time.sleep(1.5)
    return ("down", last)


def restart_unit(unit):
    rc, out = systemctl(["restart"], unit)
    if rc == 0:
        log("  restarted service %s" % unit)
    else:
        log("  restart of %s failed (%s)" % (unit, out.strip()))


def restart_browser():
    subprocess.run(["pkill", "-9", "-f", BROWSER_PGREP], capture_output=True,
                   timeout=10)
    log("  killed hung --kiosk browser (session will relaunch it)")


def reboot(reason):
    log("*** THRESHOLD (%d) reached -- %s -- rebooting as last resort ***"
        % (THRESHOLD, reason))
    try:
        subprocess.Popen(["systemctl", "reboot"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        log("reboot failed to start: %r" % (e,))


def cycle():
    state = read_state()
    up = system_uptime()

    # During startup grace the services are still coming up -- don't churn the
    # failure counter or reboot on normal boot-time ordering.
    if up < STARTUP_GRACE:
        save_state({"failures": int(state.get("failures", 0)),
                    "last_reboot": state.get("last_reboot"),
                    "reason": "startup grace (%.0fs)" % STARTUP_GRACE})
        log("startup grace -- uptime %.0fs < %.0fs, waiting for services to settle"
            % (up, STARTUP_GRACE))
        return

    targets = [
        {"name": "web-panel", "check": check_web_panel(),
         "restart": lambda: restart_unit("kiosk-admin")},
        {"name": "ssh", "check": check_unit("ssh"),
         "restart": lambda: restart_unit("ssh")},
        {"name": "scheduler", "check": check_unit("kiosk-scheduler"),
         "restart": lambda: restart_unit("kiosk-scheduler")},
        {"name": "browser", "check": check_browser(), "restart": restart_browser},
    ]
    down = [t for t in targets if t["check"][0] == "down"]

    if not down:
        if state.get("failures"):
            log("all healthy again -- resetting failure counter")
        save_state({"failures": 0, "last_reboot": state.get("last_reboot"),
                    "reason": None})
        return

    reasons = []
    for t in down:
        log("unhealthy %s (%s) -- recovering" % (t["name"], t["check"][1]))
        t["restart"]()
        reasons.append("%s (%s)" % (t["name"], t["check"][1]))

    failures = int(state.get("failures", 0)) + 1
    reason = "; ".join(reasons)
    log("failure #%d/%d: %s" % (failures, THRESHOLD, reason))

    last_reboot = state.get("last_reboot")
    past_cooldown = not last_reboot or \
        (time.time() - float(last_reboot)) >= COOLDOWN
    if failures >= THRESHOLD and past_cooldown:
        save_state({"failures": failures, "last_reboot": time.time(),
                    "reason": reason})
        reboot(reason)
    else:
        save_state({"failures": failures, "last_reboot": last_reboot,
                    "reason": reason})


def main():
    log("tick (interval=%ss threshold=%d cooldown=%ds startup_grace=%ss uptime=%.0fs)"
        % (INTERVAL, THRESHOLD, COOLDOWN, STARTUP_GRACE, system_uptime()))
    cycle()


if __name__ == "__main__":
    main()
