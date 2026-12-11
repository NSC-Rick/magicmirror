"""Compositor-level display commissioning (v0.9 appliance).

Two separate layers, deliberately kept apart:

- ``.display-os.json`` — COMPOSITOR state: which output, rotation
  transform, mode, scale. Owned by the OS layer: persisted to the
  compositor's autostart by ``scripts/display_commission.sh persist``
  so a reboot restores it before Runtime even launches, and applied
  by the systemd unit's ExecStartPre. Runtime reads it to VERIFY.
- ``.display.json`` — RUNTIME media transforms: scaling_mode,
  scale_percent, crop, offsets. Owned by Runtime/Studio and applied
  inside MediaEngine. Never touches the compositor.

Conflating the two is how "double rotation" and "double scaling"
defects happen, so this module only ever touches the compositor
(wlr-randr / xrandr) and reads the file; MediaEngine stays
transform-authoritative for content.

``commission()`` is the single entry point called at boot:
  intended = .display-os.json (falls back to config.yaml
             display.orientation_degrees when uncommissioned)
  probe → compare → apply transform once → re-probe → report
Everything is bounded; a host without wlr-randr/xrandr simply reports
``applier: none`` and verification stays informational.
"""

import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

from . import diagnostics

log = logging.getLogger("runtime.display")

DISPLAY_OS_FILE = ".display-os.json"

# normalized transform vocabulary → degrees
_TRANSFORMS = {"normal": 0, "0": 0, "90": 90, "180": 180, "270": 270,
               "left": 90, "inverted": 180, "right": 270}
_WLR_T = {0: "normal", 90: "90", 180: "180", 270: "270"}
_XRANDR_T = {0: "normal", 90: "left", 180: "inverted", 270: "right"}


def load_display_os(media_dir):
    """Read the compositor commissioning file. Missing/corrupt → {}."""
    try:
        d = json.loads((Path(media_dir) / DISPLAY_OS_FILE).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_display_os(media_dir, intended):
    path = Path(media_dir) / DISPLAY_OS_FILE
    data = dict(intended or {})
    data["updated_at"] = time.time()
    try:
        path.write_text(json.dumps(data, indent=2))
        return True
    except OSError:
        return False


def _norm_degrees(value):
    """Accept 90, '90', 'left', 'normal', '270' → degrees or None."""
    if value is None:
        return None
    return _TRANSFORMS.get(str(value).strip().lower())


def intended_from(display_os, cfg_display=None):
    """Merge commissioning file (authoritative) with config hints.

    Returns {rotation_degrees, transform, output, native_width,
             native_height} — any field may be None (uncommissioned).
    """
    cfg_display = cfg_display or {}
    rot = _norm_degrees(display_os.get("rotation_degrees"))
    if rot is None:
        rot = _norm_degrees(display_os.get("transform"))
    if rot is None:
        rot = _norm_degrees(cfg_display.get("orientation_degrees"))
    return {
        "rotation_degrees": rot,
        "output": display_os.get("output") or
                  cfg_display.get("output"),
        "native_width": display_os.get("native_width"),
        "native_height": display_os.get("native_height"),
        "scale": display_os.get("scale"),     # compositor scale only
        "commissioned": bool(display_os),
    }


def mismatches(probe, intended):
    """Compare probed vs intended → [{field, expected, actual}]."""
    out = []
    want = intended.get("rotation_degrees")
    got = probe.get("rotation_degrees")
    if want is not None and got is not None and want != got:
        out.append({"field": "rotation", "expected": want,
                    "actual": got})
    nw, nh = intended.get("native_width"), intended.get("native_height")
    if nw and probe.get("native_width") and \
            probe["native_width"] != nw:
        out.append({"field": "native_width", "expected": nw,
                    "actual": probe["native_width"]})
    if nh and probe.get("native_height") and \
            probe["native_height"] != nh:
        out.append({"field": "native_height", "expected": nh,
                    "actual": probe["native_height"]})
    want_scale = intended.get("scale")
    got_scale = probe.get("scale")
    if want_scale is not None and got_scale is not None and \
            abs(float(want_scale) - float(got_scale)) > 0.01:
        out.append({"field": "scale", "expected": want_scale,
                    "actual": got_scale})
    return out


def apply_os_rotation(rotation_degrees, output=None, env=None,
                      timeout=6.0):
    """One bounded attempt to set the compositor transform.

    wlr-randr on wlroots compositors, xrandr under X11/XWayland.
    Returns (ok, detail). Never raises."""
    deg = _norm_degrees(rotation_degrees)
    if deg is None:
        return False, f"unknown transform {rotation_degrees!r}"
    _, env = diagnostics.session_env(env)
    if shutil.which("wlr-randr"):
        out = output or _first_wlr_output(env)
        if not out:
            return False, "no enabled wlr-randr output"
        r = subprocess.run(
            ["wlr-randr", "--output", out, "--transform", _WLR_T[deg]],
            env=env, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return True, f"wlr-randr {out} transform {_WLR_T[deg]}"
        return False, (r.stderr or r.stdout or
                       "wlr-randr failed").strip()[:200]
    if shutil.which("xrandr"):
        out = output or _first_xrandr_output(env)
        if not out:
            return False, "no connected xrandr output"
        r = subprocess.run(
            ["xrandr", "--output", out, "--rotate", _XRANDR_T[deg]],
            env=env, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return True, f"xrandr {out} rotate {_XRANDR_T[deg]}"
        return False, (r.stderr or r.stdout or
                       "xrandr failed").strip()[:200]
    return False, "no display tool (wlr-randr/xrandr)"


def _first_wlr_output(env):
    try:
        r = subprocess.run(["wlr-randr"], env=env, capture_output=True,
                           text=True, timeout=5)
        if r.returncode == 0:
            for name, o in diagnostics._parse_wlr_randr(r.stdout) \
                    .items():
                if o.get("enabled"):
                    return name
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _first_xrandr_output(env):
    try:
        r = subprocess.run(["xrandr", "--query"], env=env,
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if " connected" in line:
                    return line.split()[0]
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def commission(media_dir, cfg_display=None, display_env=None,
               apply=True):
    """Verify/restore compositor state at boot. Returns a report:

    {intended, probed, mismatches, applied, apply_detail, verified,
     commissioned, applier}
    """
    d_os = load_display_os(media_dir)
    intended = intended_from(d_os, cfg_display)
    probe = diagnostics.probe_display(display_env)
    report = {"intended": intended, "probed": probe,
              "mismatches": [], "applied": False,
              "apply_detail": None, "verified": None,
              "commissioned": intended["commissioned"],
              "at": time.time()}
    if not probe.get("connected"):
        report["verified"] = None        # nothing to verify against
        return report
    report["mismatches"] = mismatches(probe, intended)
    if not report["mismatches"]:
        report["verified"] = True
        return report
    # mismatch — attempt restore when a rotation is commissioned
    want = intended.get("rotation_degrees")
    if apply and want is not None:
        ok, detail = apply_os_rotation(want, intended.get("output"),
                                       display_env)
        report["applied"] = ok
        report["apply_detail"] = detail
        if ok:
            time.sleep(0.5)              # compositor settle
            probe = diagnostics.probe_display(display_env)
            report["probed"] = probe
            report["mismatches"] = mismatches(probe, intended)
        report["verified"] = not report["mismatches"]
    else:
        report["verified"] = False
    return report
