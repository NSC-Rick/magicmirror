"""Stable ALSA hardware identification (v0.9 appliance readiness).

ALSA card *numbers* are transient — they depend on enumeration order,
which races USB device arrival at boot. Card *names* (`CARD=CODEC`,
`CARD=Device`, `CARD=ALSA`) are stable across reboots and re-plugs.
This module is the single place that maps a commissioned device spec
to whatever the kernel numbered it this boot.

Spec forms accepted (Playback + Capture):
  None / "default"           → system default routing (PipeWire/Pulse)
  "plughw:CARD=Name,DEV=0"   → stable form — returned as-is when the
                               card is present (commissioned choice)
  "hw:CARD=Name"             → stable form
  "hw:0" / "plughw:0" /
  "hw:0,0" / "plughw:0,0"    → transient numeric — resolved through the
                               card name: card 0's name is looked up
                               and the stable plughw:CARD= form is
                               returned, so a different boot order can
                               never silently pick another device
  "CARD=Name"                → shorthand for the card's plughw id
  anything else              → returned verbatim (e.g. "default",
                               a PipeWire node name, a VLC device id)

All shell-outs are bounded by timeouts; a host without aplay/arecord
simply returns no devices — never raises.
"""

import re
import shutil
import subprocess
import time
from pathlib import Path

_ALSA_TIMEOUT = 10.0


def _usb_card_inventory():
    """Map each /sys/class/sound/cardN to its USB identity.

    USB audio drivers assign the GENERIC names 'Device', 'Device_1',
    'Device_2'… in enumeration order — the name alone is NOT a stable
    identity when two USB audio devices coexist (the cold-boot defect:
    the speaker booted as Device while the mic claimed Device_1).
    The real identity is USB VID:PID (+ serial + physical topology
    port), read from sysfs — independent of ALSA numbering AND of the
    driver's name suffix.

    /sys/class/sound/cardN/device resolves to the card's device node
    (…/usbH/H-P/H-P:1.0/sound/cardN); the USB interface's parent dir
    carries idVendor/idProduct/serial/devpath. Hosts without sysfs
    (dev/CI) return [] — never raises.
    """
    out = []
    snd = Path("/sys/class/sound")
    try:
        cards = sorted(p for p in snd.iterdir() if p.name.startswith("card"))
    except OSError:
        return out
    for c in cards:
        card_name = None
        try:
            card_name = (c / "id").read_text().strip()
        except OSError:
            pass
        try:
            card_num = int(c.name[4:])
        except ValueError:
            card_num = None
        vid = pid = serial = devpath = None
        try:
            node = (c / "device").resolve()
            # walk ancestors until the USB device dir (has idVendor)
            for anc in (node, *node.parents):
                if (anc / "idVendor").exists():
                    vid = (anc / "idVendor").read_text().strip().lower()
                    pid = (anc / "idProduct").read_text().strip().lower()
                    try:
                        serial = (anc / "serial").read_text().strip()
                    except OSError:
                        serial = None
                    devpath = anc.name          # e.g. "1-1.3" topology
                    break
        except OSError:
            pass
        out.append({"card": card_num, "card_name": card_name,
                    "vid": vid, "pid": pid, "serial": serial,
                    "devpath": devpath})
    return out


def usb_inventory():
    """Public accessor — cached per call site, never raises."""
    try:
        return _usb_card_inventory()
    except Exception:
        return []


def _parse_aplay_l(text):
    """Parse `aplay -l` / `arecord -l` output into device dicts.

    'card 1: Device_1 [USB Audio Device], device 0: USB Audio [USB Audio]'
    → {card:1, device:0, card_name:"Device_1", name:"USB Audio Device",
       id:"plughw:CARD=Device_1,DEV=0", hw_id:"hw:1,0"}
    """
    devs = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("card "):
            continue
        try:
            card = int(line.split()[1].rstrip(":"))
            dev = int(line.split("device ")[1].split(":")[0])
            card_name = line.split("card ", 1)[1].split("[")[0]
            card_name = card_name.split(":")[-1].split(",")[0].strip()
            name = line.split("[")[1].split("]")[0] if "[" in line \
                else line
        except (ValueError, IndexError):
            continue
        devs.append({"card": card, "device": dev,
                     "card_name": card_name,
                     "name": name.strip(),
                     "id": f"plughw:CARD={card_name},DEV={dev}",
                     "hw_id": f"hw:{card},{dev}"})
    return devs


def _enrich_usb(devs):
    """Annotate each device dict with its USB identity (vid/pid/
    serial/devpath) from the sysfs card inventory — the information an
    operator needs to commission a `usb:` spec, and the report-side
    evidence of which physical device a CARD= name pointed at."""
    inv = {c["card"]: c for c in _usb_card_inventory()}
    for d in devs:
        u = inv.get(d.get("card"))
        if u and u.get("vid"):
            d["usb"] = {"vid": u["vid"], "pid": u["pid"],
                        "serial": u["serial"], "devpath": u["devpath"],
                        "spec": f"usb:{u['vid']}:{u['pid']}"}
    return devs


def playback_devices():
    """`aplay -l` → list of playback device dicts ([] without ALSA)."""
    if not shutil.which("aplay"):
        return []
    try:
        out = subprocess.run(["aplay", "-l"], capture_output=True,
                             text=True, timeout=_ALSA_TIMEOUT).stdout
    except Exception:
        return []
    return _enrich_usb(_parse_aplay_l(out))


def capture_devices():
    """`arecord -l` → list of capture device dicts ([] without ALSA)."""
    if not shutil.which("arecord"):
        return []
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True,
                             text=True, timeout=_ALSA_TIMEOUT).stdout
    except Exception:
        return []
    return _enrich_usb(_parse_aplay_l(out))


_NUMERIC_RE = re.compile(
    r"^(?:plug)?hw:(?P<card>\d+)(?:,(?P<dev>\d+))?$")
_STABLE_RE = re.compile(
    r"^(?P<kind>(?:plug)?hw):CARD=(?P<name>[^,]+)(?:,DEV=(?P<dev>\d+))?$")


def _stable_form(kind, card_name, dev):
    return f"plughw:CARD={card_name},DEV={dev if dev is not None else 0}"


def _match_usb_spec(spec, devices, usb_inventory, info):
    """Resolve a `usb:`-commissioned spec to this boot's ALSA id.

    Spec grammar (commas/quotes stripped earlier):
        usb:{vid}:{pid}              — VID:PID match
        usb:{vid}:{pid}@{devpath}    — + physical port, e.g. @1-1.3
        usb:{vid}:{pid}:{serial}     — + serial string

    Resolution walks the sysfs card inventory — NOT the ALSA card
    name, which is enumeration-order-dependent for same-named USB
    devices (the cold-boot defect: speaker claimed 'Device', mic
    claimed 'Device_1'). The matched card then maps onto the
    aplay/arecord `devices` list. Two distinct failure reasons are
    recorded: USB device absent vs. present-but-wrong-endpoint-kind.
    Returns the id or None."""
    m = re.match(r"^usb:([0-9a-fA-F]{4}):([0-9a-fA-F]{4})"
                 r"(?:@([^:]+))?(?::(.+))?$", spec)
    if not m:
        info["reason"] = ("malformed usb spec (expected "
                          "usb:vid:pid[@devpath][:serial])")
        return None
    vid, pid = m.group(1).lower(), m.group(2).lower()
    want_path, want_serial = m.group(3), m.group(4)
    info["usb"] = {"vid": vid, "pid": pid, "serial": want_serial,
                   "devpath": want_path}
    if usb_inventory is None:
        usb_inventory = _usb_card_inventory()
    matches = [c for c in usb_inventory
               if c["vid"] == vid and c["pid"] == pid]
    if want_serial is not None:
        matches = [c for c in matches if c["serial"] == want_serial]
    if want_path is not None:
        matches = [c for c in matches if c["devpath"] == want_path]
    if not matches:
        info["reason"] = (f"usb {vid}:{pid}"
                          + (f" serial {want_serial}"
                             if want_serial else "")
                          + (f" @{want_path}" if want_path else "")
                          + " not enumerated")
        return None
    if len(matches) > 1:
        info["reason"] = (f"usb {vid}:{pid} matches {len(matches)} "
                          "cards — pin serial or @devpath")
        info["candidates"] = [
            {k: c[k] for k in ("card_name", "serial", "devpath")}
            for c in matches]
        return None
    card = matches[0]
    info["usb"]["card_name"] = card["card_name"]
    info["usb"]["serial"] = card["serial"]
    info["usb"]["devpath"] = card["devpath"]
    for d in devices:
        if d.get("card_name") == card["card_name"]:
            return d["id"]
    info["reason"] = (f"usb {vid}:{pid} present (card "
                      f"{card['card_name']}) but has no matching "
                      "endpoint")
    return None


def resolve_alsa_id(spec, devices, default_dev=0, usb_inventory=None):
    """Resolve a commissioned spec to the device string to hand ALSA.

    Returns (resolved_id, info) — info explains the decision:
      {matched: True/False, stable_id, card_name, reason}
    `resolved_id` is None when the spec can't be satisfied (caller may
    fall back to 'default' or keep retrying for delayed USB enum).
    """
    devices = devices or []
    if not spec or spec == "default":
        return "default", {"matched": spec in (None, "default"),
                           "stable_id": None,
                           "reason": "system default"}
    spec = str(spec).strip()

    # usb:VID:PID[@devpath][:serial] — the ONLY identity stable under
    # USB enumeration-order changes; resolves to a CARD-name id.
    if spec.startswith("usb:"):
        info = {"matched": False, "stable_id": None}
        rid = _match_usb_spec(spec, devices, usb_inventory, info)
        info["matched"] = rid is not None
        info["stable_id"] = rid
        if rid is not None:
            info["card_name"] = info.get(
                "usb", {}).get("card_name")
            info["reason"] = "usb identity resolved"
        return rid, info

    # CARD=Name shorthand → first matching card
    if spec.startswith("CARD="):
        name = spec.split("=", 1)[1]
        d = next((d for d in devices if d["card_name"] == name), None)
        if d:
            return d["id"], {"matched": True, "stable_id": d["id"],
                             "card_name": name,
                             "reason": "card-name match"}
        return None, {"matched": False, "card_name": name,
                      "reason": "card not enumerated"}

    m = _STABLE_RE.match(spec)
    if m:
        name, dev = m.group("name"), m.group("dev")
        dev = int(dev) if dev is not None else default_dev
        d = next((d for d in devices if d["card_name"] == name
                  and d["device"] == dev), None)
        if d is None:
            d = next((d for d in devices if d["card_name"] == name), None)
        if d:
            return d["id"], {"matched": True, "stable_id": d["id"],
                             "card_name": name,
                             "reason": "stable form verified"}
        return None, {"matched": False, "card_name": name,
                      "reason": "commissioned card not enumerated"}

    m = _NUMERIC_RE.match(spec)
    if m:
        card, dev = int(m.group("card")), m.group("dev")
        dev = int(dev) if dev is not None else default_dev
        d = next((d for d in devices if d["card"] == card
                  and d["device"] == dev), None)
        if d:
            return d["id"], {"matched": True, "stable_id": d["id"],
                             "card_name": d["card_name"],
                             "reason": "numeric id resolved to stable "
                                       "card-name form"}
        return None, {"matched": False, "card": card, "device": dev,
                      "reason": "card number not enumerated"}

    # Unknown form — pass through verbatim (PipeWire node, VLC id, ...)
    return spec, {"matched": True, "stable_id": None,
                  "reason": "non-ALSA spec — passed through"}


def resolve_playback(spec, usb_inventory=None):
    return resolve_alsa_id(spec, playback_devices(),
                           usb_inventory=usb_inventory)


def resolve_capture(spec, usb_inventory=None):
    return resolve_alsa_id(spec, capture_devices(),
                           usb_inventory=usb_inventory)


def wait_for_device(spec, kind="playback", timeout_s=25.0, poll_s=1.0,
                    now=None, sleep=None, usb_inventory=None):
    """Bounded wait for a commissioned device to enumerate.

    Delayed USB enumeration at boot is normal (the AOC audio device
    takes ~1-3 s after power). Returns (resolved_id, info, waited_s).
    kind: 'playback' (aplay) | 'capture' (arecord).
    usb_inventory: injectable sysfs snapshot for tests — None re-reads
    /sys/class/sound each poll (required: enumeration IS the thing
    we're waiting on).
    """
    now = now or time.time
    sleep = sleep or time.sleep
    fn = playback_devices if kind == "playback" else capture_devices
    t0 = now()
    while True:
        inv = _usb_card_inventory() if usb_inventory is None \
            else usb_inventory
        rid, info = resolve_alsa_id(spec, fn(), usb_inventory=inv)
        if rid is not None:
            info["waited_s"] = round(now() - t0, 1)
            return rid, info
        if now() - t0 >= timeout_s:
            info["waited_s"] = round(now() - t0, 1)
            info["timed_out"] = True
            return None, info
        sleep(poll_s)
