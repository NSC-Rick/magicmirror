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

_ALSA_TIMEOUT = 10.0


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


def playback_devices():
    """`aplay -l` → list of playback device dicts ([] without ALSA)."""
    if not shutil.which("aplay"):
        return []
    try:
        out = subprocess.run(["aplay", "-l"], capture_output=True,
                             text=True, timeout=_ALSA_TIMEOUT).stdout
    except Exception:
        return []
    return _parse_aplay_l(out)


def capture_devices():
    """`arecord -l` → list of capture device dicts ([] without ALSA)."""
    if not shutil.which("arecord"):
        return []
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True,
                             text=True, timeout=_ALSA_TIMEOUT).stdout
    except Exception:
        return []
    return _parse_aplay_l(out)


_NUMERIC_RE = re.compile(
    r"^(?:plug)?hw:(?P<card>\d+)(?:,(?P<dev>\d+))?$")
_STABLE_RE = re.compile(
    r"^(?P<kind>(?:plug)?hw):CARD=(?P<name>[^,]+)(?:,DEV=(?P<dev>\d+))?$")


def _stable_form(kind, card_name, dev):
    return f"plughw:CARD={card_name},DEV={dev if dev is not None else 0}"


def resolve_alsa_id(spec, devices, default_dev=0):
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


def resolve_playback(spec):
    return resolve_alsa_id(spec, playback_devices())


def resolve_capture(spec):
    return resolve_alsa_id(spec, capture_devices())


def wait_for_device(spec, kind="playback", timeout_s=25.0, poll_s=1.0,
                    now=None, sleep=None):
    """Bounded wait for a commissioned device to enumerate.

    Delayed USB enumeration at boot is normal (the AOC audio device
    takes ~1-3 s after power). Returns (resolved_id, info, waited_s).
    kind: 'playback' (aplay) | 'capture' (arecord).
    """
    now = now or time.time
    sleep = sleep or time.sleep
    fn = playback_devices if kind == "playback" else capture_devices
    t0 = now()
    while True:
        rid, info = resolve_alsa_id(spec, fn())
        if rid is not None:
            info["waited_s"] = round(now() - t0, 1)
            return rid, info
        if now() - t0 >= timeout_s:
            info["waited_s"] = round(now() - t0, 1)
            info["timed_out"] = True
            return None, info
        sleep(poll_s)
