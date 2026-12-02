#!/usr/bin/env python3
"""Kiosk schedule daemon.

Enforces two kinds of daily events from /etc/kiosk/config.json:

  schedule.display_off_times : ["21:00", ...]   turn the display OFF at these times
  schedule.display_on_times  : ["07:00", ...]   turn the display back ON
  schedule.auto_reboot_time  : "03:30" | ""     daily auto-reboot ("" = disabled)

Display state is computed as a small state machine over every event instance
in [yesterday 00:00 .. now], so the daemon always converges to the correct
state — including right after a boot or restart that lands inside an "off"
window (the screen then stays dark until the next on-time). An auto-reboot
that falls inside an off window simply reboots with the display still off.

Each event fires at most once per day; the reboot guard is persisted in
/var/lib/kiosk/scheduler-state.json so a service restart cannot re-fire it.

Status for the admin panel is written to /run/kiosk-scheduler-status.json.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta

CONFIG_PATH = "/etc/kiosk/config.json"
STATE_FILE = "/var/lib/kiosk/scheduler-state.json"
STATUS_FILE = "/run/kiosk-scheduler-status.json"
# Last display state the daemon forced, used as a fallback when `xset q` can't
# report the live monitor state (common on systems where DPMS reporting is
# unavailable) so scheduled on/off events still fire instead of being skipped.
# Stored in a dict so tick() can mutate it without a `global` declaration.
_LAST_STATE = {"display": "on"}
TICK_SECONDS = 15
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

def _kiosk_user():
    """Autologin account from the LightDM config (install-kiosk.sh may set a
    custom KIOSK_USER) — default kiosk-auto."""
    try:
        with open("/etc/lightdm/lightdm.conf.d/10-kiosk.conf") as f:
            for line in f:
                if line.startswith("autologin-user="):
                    return line.split("=", 1)[1].strip() or "kiosk-auto"
    except OSError:
        pass
    return "kiosk-auto"


X_ENV = dict(os.environ, DISPLAY=":0",
             XAUTHORITY=f"/home/{_kiosk_user()}/.Xauthority")


def log(msg):
    print(f"[kiosk-scheduler] {msg}", flush=True)


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def valid_times(value):
    """Return the list if it is a list of 'HH:MM' strings, else None."""
    if not isinstance(value, list) or len(value) > 24:
        return None
    out = []
    for t in value:
        if not isinstance(t, str) or not TIME_RE.match(t):
            return None
        out.append(t)
    return sorted(set(out))


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def instances(times, day):
    """All event datetimes for `times` on the given calendar day."""
    out = []
    for t in times:
        h, m = (int(x) for x in t.split(":"))
        try:
            out.append(day.replace(hour=h, minute=m, second=0, microsecond=0))
        except ValueError:
            pass
    return sorted(out)


def expected_display_state(off_times, on_times, now):
    """Walk every event instance in [yesterday 00:00 .. now] chronologically.

    The display defaults to ON; each off/on time flips it. Returns "on" or
    "off". Pure function — unit-testable without X.
    """
    state = "on"
    events = []
    for day in (now - timedelta(days=1), now):
        events += [(t, "off") for t in instances(off_times, day)]
        events += [(t, "on") for t in instances(on_times, day)]
    events.sort(key=lambda e: e[0])
    for t, s in events:
        if t <= now:
            state = s
    return state


def next_events(off_times, on_times, now):
    """Upcoming event descriptions (for the admin panel)."""
    out = []
    for kind, times in (("off", off_times), ("on", on_times)):
        for t in instances(times, now) + instances(times, now + timedelta(days=1)):
            if t > now:
                when = "today" if t.date() == now.date() else "tomorrow"
                out.append((t, f"{t.strftime('%H:%M')} {kind} ({when})"))
    return [desc for _, desc in sorted(out)[:6]]


def xset(args):
    try:
        p = subprocess.run(["xset"] + args, env=X_ENV, capture_output=True,
                           text=True, timeout=15)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)

_ROT_NAMES = {0: "normal", 90: "right", 180: "inverted", 270: "left"}


def _xrandr(args):
    try:
        p = subprocess.run(["xrandr"] + args, env=X_ENV, capture_output=True,
                           text=True, timeout=15)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def _display_output():
    """(name, mode, rate, rotation, pos) for the primary output, from the SAME
    display config kiosk-launch.sh applies at boot -- so --off/--restore use
    known-good values instead of fragile live parsing. Falls back to scanning
    `xrandr -q` for a connected output when config has no explicit outputs."""
    cfg = load_config()
    d = cfg.get("display") or {}
    outs = d.get("outputs") if isinstance(d.get("outputs"), dict) and d.get("outputs") else None
    if outs:
        for name, o in outs.items():
            if not isinstance(o, dict):
                continue
            if not bool(o.get("enabled", True)):
                continue
            pos = o.get("pos")
            return name, str(o.get("resolution") or "1920x1080"), \
                o.get("refresh_rate", 60), int(o.get("rotation", 0) or 0), pos
    # legacy single-display: discover the connected output name once.
    rc, out = _xrandr(["-q"])
    if rc == 0:
        for line in out.splitlines():
            s = line.strip()
            m = re.match(r"^(\S+)\s+connected", s)
            if m:
                return m.group(1), str(d.get("resolution") or "1920x1080"), \
                    d.get("refresh_rate", 60), int(d.get("rotation", 0) or 0), None
    return None


def display_actual():
    """'on', 'off', or None when X is not reachable."""
    rc, out = xset(["q"])
    if rc != 0:
        return None
    low = out.lower()
    if "monitor is off" in low:
        return "off"
    if "monitor is on" in low:
        return "on"
    return None


def set_display(state):
    """Force the panel on/off via DPMS.

    Enables DPMS first because many panels ship with it disabled -- when DPMS is
    off, `xset dpms force <state>` is frequently a no-op and `xset q` reports the
    monitor as 'unknown', so a scheduled on/off would silently do nothing. We
    retry read-back, and treat a successful force command as success even when we
    can't confirm it (the panel is blanked though xset can't report it)."""
    # Mechanism 1: DPMS -- standard, but frequently a no-op on panels whose
    # driver/monitor reports no DPMS (then xset q says 'unknown').
    rc, out = xset(["dpms", "on"])
    dpms_rc, dpms_out = xset(["dpms", "force", state])
    actual = display_actual()
    if actual == state:
        return True
    # Mechanism 2: xrandr -- physically cut/rebuild the output. This is what
    # actually blanks a panel that ignores DPMS; uses the exact mode kiosk-launch.sh
    # applies at boot so restore is safe.
    info = _display_output()
    if info:
        name, mode, rate, rot, pos = info
        if state == "off":
            rr, ro = _xrandr(["--output", name, "--off"])
        else:
            args = ["--output", name, "--mode", mode, "--rate", str(rate),
                    "--rotate", _ROT_NAMES.get(rot, "normal")]
            if pos and isinstance(pos, (list, tuple)) and len(pos) == 2:
                args += ["--pos", "%s+%s" % (int(pos[0]), int(pos[1]))]
            rr, ro = _xrandr(args)
        detail = (ro or dpms_out or "").strip()
        log(f"display {state}: dpms rc={dpms_rc} xrandr rc={rr} {('[' + detail + ']') if detail else ''}")
        # --off reliably blanks the physical panel; trust it even though we can't
        # read the state back (xset q still reports 'unknown' on these panels).
        return True
    if actual is None and dpms_rc == 0:
        log(f"display {state}: DPMS force accepted (monitor read-back unknown)")
        return True
    return False


def do_reboot():
    log("auto-reboot time reached — rebooting now")
    try:
        subprocess.Popen(["systemctl", "reboot"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        log(f"reboot failed to start: {e!r}")


def write_status(status):
    try:
        with open(STATUS_FILE, "w") as f:
            json.dump(status, f)
    except OSError:
        pass


def tick():
    now = datetime.now()
    sched = load_config().get("schedule", {}) or {}
    off_times = valid_times(sched.get("display_off_times")) or []
    on_times = valid_times(sched.get("display_on_times")) or []
    reboot_time = sched.get("auto_reboot_time")

    state_file = load_state()
    status = {
        "expected_display": None,
        "actual_display": None,
        "auto_reboot_time": reboot_time if TIME_RE.match(str(reboot_time)) else "",
        "last_reboot_date": state_file.get("last_reboot_date"),
        "next_events": next_events(off_times, on_times, now),
        "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
    }

    # --- display schedule -------------------------------------------------
    if off_times or on_times:
        expected = expected_display_state(off_times, on_times, now)
        status["expected_display"] = expected
        # Prefer a live read-back; if xset can't report the state (common when
        # DPMS reporting is unavailable), fall back to the last state we enforced
        # so scheduled events still fire instead of silently doing nothing.
        actual = display_actual()
        if actual is None:
            actual = _LAST_STATE["display"]
        status["actual_display"] = actual
        if actual != expected:
            log(f"display {actual} -> enforcing scheduled {expected}")
            set_display(expected)
            _LAST_STATE["display"] = expected
            live = display_actual()
            status["actual_display"] = live if live is not None else expected

    # --- auto reboot (once per day, persisted guard) -----------------------
    if TIME_RE.match(str(reboot_time or "")):
        h, m = (int(x) for x in str(reboot_time).split(":"))
        today_rb = now.replace(hour=h, minute=m, second=0, microsecond=0)
        today_str = now.strftime("%Y-%m-%d")
        if now >= today_rb and state_file.get("last_reboot_date") != today_str:
            save_state({**state_file, "last_reboot_date": today_str})
            status["reboot_fired"] = True
            do_reboot()

    write_status(status)


def main():
    log(f"started (pid {os.getpid()}, tick every {TICK_SECONDS}s)")
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001 — never die on a bad tick
            log(f"tick error: {e!r}")
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    main()
