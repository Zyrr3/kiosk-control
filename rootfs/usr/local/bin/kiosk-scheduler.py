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
# Last display state the daemon *believed* it enforced, used as a fallback when
# no mechanism can report the live panel state (common where DPMS and DRM
# read-back are unavailable) so scheduled on/off events still fire instead of
# being skipped. Stored in a dict so tick() can mutate it without `global`.
# "retry_log" throttles repeated failure logs for a stubborn panel.
_LAST_STATE = {"display": "on", "retry_log": 0.0}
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

# Kernel `enable` accepts several boolean spellings; kstrtobool (used by the
# DRM connector store) does NOT accept "disable"/"enable", so we try the forms
# that actually work, in order, and fall back only if every one is rejected.
_DRM_VALUES = {"off": ("0", "false", "disable"), "on": ("1", "true", "enable")}
_ROT_NAMES = {0: "normal", 90: "right", 180: "inverted", 270: "left"}


def _xrandr(args):
    try:
        p = subprocess.run(["xrandr"] + args, env=X_ENV, capture_output=True,
                           text=True, timeout=15)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def _vcgencmd(args):
    """Run Raspberry Pi firmware tool; (-1, msg) when unavailable (non-Pi)."""
    try:
        p = subprocess.run(["vcgencmd"] + args, capture_output=True,
                           text=True, timeout=10)
        return p.returncode, (p.stdout or "").strip()
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def _pi_display_set(state):
    """Firmware-level panel power via `vcgencmd display_power` — the most
    reliable way to actually blank a Raspberry Pi screen (it cuts power at the
    VideoCore level, below X/DRM). Returns True if the firmware accepted it."""
    rc, out = _vcgencmd(["display_power", "0" if state == "off" else "1"])
    ok = rc == 0 and re.search(r"display_power=(\d)", out) is not None
    log(f"vcgencmd display_power {state}: rc={rc} [{out[:80]}]")
    return ok


def _pi_display_actual():
    """'on'/'off' from firmware, or None when vcgencmd is unavailable."""
    rc, out = _vcgencmd(["display_power"])
    if rc == 0:
        m = re.search(r"display_power=(\d)", out)
        if m:
            return "off" if m.group(1) == "0" else "on"
    return None


def _drm_connectors():
    """Names of DRM connectors currently 'connected' (e.g. card0-DPI-1), so we
    can blank/restore the physical panel via /sys/class/drm/<conn>/enable --
    bypassing X and DPMS, which Raspberry Pi touchscreens usually ignore."""
    out = []
    base = "/sys/class/drm"
    try:
        for entry in os.listdir(base):
            if not re.match(r"^card\d-[^\./]+$", entry):
                continue
            try:
                with open(os.path.join(base, entry, "status")) as f:
                    if f.read().strip() != "connected":
                        continue
            except OSError:
                continue
            if os.path.exists(os.path.join(base, entry, "enable")):
                out.append(entry)
    except OSError:
        pass
    return out


def _drm_set(state):
    """Blank (disable) or restore (enable) every connected DRM connector.
    Tries each accepted boolean spelling until the kernel accepts one, because
    the sysfs `enable` store rejects strings like \"disable\"/\"enable\". Returns
    True if at least one connector was written successfully."""
    ok = False
    for name in _drm_connectors():
        enable = f"/sys/class/drm/{name}/enable"
        tried = []
        wrote = False
        for val in _DRM_VALUES.get(state, ()):
            tried.append(val)
            try:
                with open(enable, "w") as f:
                    f.write(val)
                log(f"drm {name}: wrote '{val}' (blank={state})")
                ok = True
                wrote = True
                break
            except OSError as e:
                log(f"drm {name}: '{val}' rejected ({e!r}), trying next")
        if not wrote:
            log(f"drm {name}: none of {tried} accepted")
    return ok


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
    """'on', 'off', or None when state can't be determined.

    Aggregates every readable signal — firmware (vcgencmd), X DPMS, and the
    kernel DRM connector enable state — because a panel blanked via one
    mechanism may still report differently to another. If ANY source reports
    'off' we treat the panel as off (that is what enforcement targets); if all
    readable sources say 'on' it is on; None when nothing is readable."""
    signals = []
    fw = _pi_display_actual()
    if fw:
        signals.append(fw)
    rc, out = xset(["q"])
    if rc == 0:
        low = out.lower()
        if "monitor is off" in low:
            signals.append("off")
        elif "monitor is on" in low:
            signals.append("on")
    for name in _drm_connectors():
        try:
            with open(f"/sys/class/drm/{name}/enable") as f:
                v = f.read().strip()
        except OSError:
            continue
        if v == "disable":
            signals.append("off")
        elif v == "enable":
            signals.append("on")
    if "off" in signals:
        return "off"
    if "on" in signals:
        return "on"
    return None


def set_display(state):
    """Force the panel on/off, trying every mechanism in order of reliability
    for a Raspberry Pi kiosk touchscreen (which usually ignores DPMS and where
    `xrandr --off` alone often doesn't visibly blank the driver-connected panel).

    Order: firmware vcgencmd -> kernel DRM connector -> xrandr physical output
    -> DPMS. Every step is logged to journalctl so a blanking failure is visible
    instead of silent. Returns True only if at least one mechanism actually
    accepted the request, so tick() knows whether it can trust an unverified
    write."""
    applied = False
    # Mechanism 0: firmware power (vcgencmd) -- cuts the panel at VideoCore
    # level; the most reliable blank on a Pi and readable back for verification.
    if _pi_display_set(state):
        applied = True
    # Mechanism 1: kernel DRM -- write <connector>/enable = disable/enable.
    # Most reliable way to physically blank a Pi DPI/DSI panel that ignores DPMS;
    # it talks to the driver, not X. Restoring writes 'enable' back.
    if _drm_set(state):
        log(f"display {state}: applied via DRM sysfs")
        applied = True
    # Mechanism 2: xrandr -- physically cut/rebuild the output using the exact
    # mode kiosk-launch.sh applies at boot, so restore is safe.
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
        log(f"display {state}: xrandr rc={rr} name={name} [{(ro or '').strip()[:120]}]")
        if rr == 0:
            applied = True
    else:
        log(f"display {state}: no xrandr output resolved")
    # Mechanism 3: DPMS -- harmless fallback; some panels still honour it.
    dpms_rc, _ = xset(["dpms", "force", state])
    log(f"display {state}: dpms force rc={dpms_rc}")
    if dpms_rc == 0:
        applied = True
    return applied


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
        # Prefer a live read-back; when no mechanism can report the panel state
        # fall back to the last state we believed we enforced so scheduled events
        # still fire instead of being skipped.
        live = display_actual()
        believed = live if live is not None else _LAST_STATE["display"]
        status["actual_display"] = believed
        if believed != expected:
            applied = set_display(expected)
            verify = display_actual()
            if verify == expected:
                # Confirmed by a read-back — the panel really changed state.
                _LAST_STATE["display"] = expected
                status["actual_display"] = verify
                log(f"display {expected}: confirmed by read-back")
            elif applied and live is None:
                # A mechanism accepted the write but nothing can report the
                # resulting state (no DPMS/DRM/vcgencmd read-back). Trust it so
                # we don't re-enforce every tick, but flag it as unverified.
                _LAST_STATE["display"] = expected
                status["actual_display"] = f"{expected} (unverified)"
                log(f"display {expected}: applied but state unreadable "
                    f"(not verified)")
            else:
                # Not confirmed and either the write failed or a read-back shows
                # a conflicting state. Do NOT mark it done (that was the old bug
                # that left the screen on); keep enforcing next tick, throttling
                # the log so a stubborn panel doesn't flood journalctl.
                now_ts = time.time()
                if now_ts - _LAST_STATE.get("retry_log", 0) >= 60:
                    _LAST_STATE["retry_log"] = now_ts
                    log(f"display {expected}: not applied/confirmed "
                        f"(applied={applied}, read-back={verify}) — retrying")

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
