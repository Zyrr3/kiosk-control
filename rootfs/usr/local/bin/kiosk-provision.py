#!/usr/bin/env python3
"""First-boot provisioning for the kiosk image.

Reads /boot/kiosk.conf (an INI file on the FAT boot partition, editable from
any OS before first boot) and applies it:

    [wifi]
    ssid=MyNetwork
    password=secret            # omit for open networks

    [ethernet]                 # optional — wired interface settings
    mode=dhcp                  # dhcp | static
    address=192.168.1.50       # static only
    netmask=255.255.255.0      # static only
    gateway=192.168.1.1        # optional
    dns=1.1.1.1,8.8.8.8        # optional

    [admin]                    # optional — change the admin-panel password
    password=newpassword

    [kiosk]                    # optional — change the kiosk URL
    url=https://example.com

Rules:
  * Every section that is present and has at least one key is applied.
  * If ANY section fails, /boot/kiosk.conf is left in place so it is retried
    on the next boot (e.g. Wi-Fi AP not reachable yet).
  * On full success the file is archived to /var/lib/kiosk/provisioned/ and
    removed from /boot — it never applies twice.

Logs go to stdout, captured by journald: `journalctl -u kiosk-provision`.
"""
import configparser
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time

CONF = "/boot/kiosk.conf"
CONFIG_PATH = "/etc/kiosk/config.json"
ARCHIVE_DIR = "/var/lib/kiosk/provisioned"
PBKDF2_ITERATIONS = 100_000


def log(msg):
    print(f"[kiosk-provision] {msg}", flush=True)


def run(cmd, timeout=90):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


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


def apply_wifi(ssid, password):
    rc, out = run(["nmcli", "-t", "-f", "NAME,SSID", "connection", "show"])
    con_name = None
    for line in (out or "").splitlines():
        name, _, s = line.partition(":")
        if s == ssid:
            con_name = name
            break
    if con_name is None:
        rc, out = run(["nmcli", "con", "add", "type", "wifi",
                       "con-name", ssid, "ssid", ssid])
        if rc != 0:
            raise RuntimeError(f"could not create Wi-Fi profile: {out.strip()}")
        con_name = ssid
    if password:
        run(["nmcli", "con", "modify", con_name,
             "802-11-wireless-security.psk", password])
    else:
        run(["nmcli", "con", "modify", con_name,
             "802-11-wireless-security.key-mgmt", "none"])
    log(f"saved Wi-Fi profile '{ssid}'")
    # Best effort: connect now if the adapter is up. The saved profile means
    # NetworkManager will also auto-connect later when the AP appears.
    cmd = ["nmcli", "dev", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    rc, out = run(cmd)
    if rc != 0:
        log(f"note: live Wi-Fi connect failed ({out.strip()}); "
            f"profile saved — will auto-connect when available")


def apply_ethernet(mode, address=None, netmask=None, gateway=None, dns=None):
    rc, out = run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
    con = None
    for line in (out or "").splitlines():
        name, _, t = line.partition(":")
        if t == "802-3-ethernet":
            con = name
            break
    if not con:
        rc, out = run(["nmcli", "con", "add", "type", "ethernet",
                       "con-name", "wired-kiosk", "ifname", "eth0"])
        if rc != 0:
            raise RuntimeError(f"could not create wired connection: {out.strip()}")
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
        raise ValueError("ethernet mode must be 'dhcp' or 'static'")
    for c in cmds:
        rc, out = run(c)
        if rc != 0:
            raise RuntimeError(f"nmcli failed: {out.strip()}")
    log(f"wired connection '{con}' set to {mode}")
    rc, out = run(["nmcli", "con", "up", con])
    if rc != 0:
        log(f"note: live apply failed ({out.strip()}); settings saved for next boot")


def _hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                               PBKDF2_ITERATIONS).hex()


def apply_admin_password(new_password):
    if not 4 <= len(new_password) <= 256:
        raise ValueError("admin password must be 4..256 chars")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    salt = secrets.token_hex(8)
    cfg["auth"] = {"password_hash": _hash_password(new_password, salt),
                   "salt": salt}
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)
    log("admin panel password updated")


def apply_kiosk_url(url):
    if not re.match(r"^(https?|file)://\S+$", url or ""):
        raise ValueError(f"invalid kiosk URL: {url!r}")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("kiosk", {})["url"] = url
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)
    log(f"kiosk URL set to {url}")


def main():
    if not os.path.isfile(CONF):
        return 0  # nothing to do — normal steady state

    cp = configparser.ConfigParser()
    try:
        with open(CONF, "r", encoding="utf-8") as f:
            cp.read_file(f)
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: cannot parse {CONF}: {e!r} — left in place for retry")
        return 1

    jobs = []
    if "wifi" in cp and (cp["wifi"].get("ssid") or "").strip():
        ssid = cp["wifi"]["ssid"].strip()
        password = (cp["wifi"].get("password") or "").strip()
        jobs.append(("wifi", lambda: apply_wifi(ssid, password)))
    if "ethernet" in cp and (cp["ethernet"].get("mode") or "").strip():
        mode = cp["ethernet"]["mode"].strip().lower()
        address = (cp["ethernet"].get("address") or "").strip()
        netmask = (cp["ethernet"].get("netmask") or "").strip()
        gateway = (cp["ethernet"].get("gateway") or "").strip()
        dns_raw = cp["ethernet"].get("dns") or ""
        dns = [d.strip() for d in re.split(r"[,\s]+", dns_raw) if d.strip()]
        jobs.append(("ethernet", lambda: apply_ethernet(
            mode, address=address, netmask=netmask, gateway=gateway, dns=dns)))
    if "admin" in cp and (cp["admin"].get("password") or "").strip():
        pw = cp["admin"]["password"]
        jobs.append(("admin", lambda: apply_admin_password(pw)))
    if "kiosk" in cp and (cp["kiosk"].get("url") or "").strip():
        url = cp["kiosk"]["url"].strip()
        jobs.append(("kiosk", lambda: apply_kiosk_url(url)))

    if not jobs:
        log(f"{CONF} has no recognizable sections — removing it")
        os.remove(CONF)
        return 0

    failures = []
    for name, fn in jobs:
        try:
            fn()
            log(f"section [{name}] applied OK")
        except Exception as e:  # noqa: BLE001
            failures.append((name, str(e)))
            log(f"ERROR section [{name}]: {e!r}")

    if failures:
        log("provisioning incomplete — /boot/kiosk.conf left in place "
            f"for retry on next boot ({len(failures)} failed)")
        return 1

    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.move(CONF, os.path.join(ARCHIVE_DIR, f"{stamp}.conf"))
    log("provisioning complete — config archived to "
        f"{ARCHIVE_DIR}/{stamp}.conf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
