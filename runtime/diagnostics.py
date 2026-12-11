"""System + display diagnostics — psutil when present, /proc//sys fallbacks.

Values that cannot be measured are reported as None with a `supported: false`
flag rather than being faked — Studio distinguishes measured/unavailable.
"""

import glob
import os
import re
import shutil
import subprocess
import time

try:
    import psutil
except ImportError:
    psutil = None

_started = time.time()


def _cpu_percent():
    if psutil:
        return psutil.cpu_percent(interval=None)
    return None


def _mem_percent():
    if psutil:
        return psutil.virtual_memory().percent
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.strip().split()[0])
        total, avail = info.get("MemTotal"), info.get("MemAvailable")
        if total:
            return round(100 * (1 - avail / total), 1)
    except (OSError, ValueError, KeyError):
        pass
    return None


def _cpu_temp():
    if psutil and hasattr(psutil, "sensors_temperatures"):
        try:
            temps = psutil.sensors_temperatures()
            for entries in temps.values():
                if entries:
                    return round(entries[0].current, 1)
        except Exception:
            pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        return None


def _pi_model():
    try:
        return _read("/proc/device-tree/model").strip("\x00\n ") or None
    except OSError:
        return None


def _read(p):
    with open(p, errors="replace") as f:
        return f.read()


def _os_version():
    try:
        for line in _read("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    return None


def _throttled():
    """vcgencmd get_throttled → undervoltage/throttle flags (Pi only)."""
    if not shutil.which("vcgencmd"):
        return None
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"0x([0-9a-fA-F]+)", out)
        if not m:
            return None
        bits = int(m.group(1), 16)
        return {
            "raw": hex(bits),
            "undervoltage_now": bool(bits & 0x1),
            "freq_capped_now": bool(bits & 0x2),
            "throttled_now": bool(bits & 0x4),
            "undervoltage_occurred": bool(bits & 0x10000),
            "throttling_occurred": bool(bits & 0x40000),
        }
    except (subprocess.SubprocessError, ValueError):
        return None


def _wayland_socket():
    """Find a live Wayland socket even when the runtime was launched via SSH
    (env vars absent). Returns (xdg_runtime_dir, socket_name) or None."""
    for path in sorted(glob.glob("/run/user/*/wayland-*")):
        name = os.path.basename(path)
        if name.endswith(".lock"):
            continue
        if os.path.exists(path):
            return os.path.dirname(path), name
    return None


def session_env(extra_env=None):
    """Graphical-session environment: wayland|x11|none + env vars needed to
    reach the compositor from an SSH-launched process."""
    env = dict(extra_env or {})
    for k, v in os.environ.items():
        env.setdefault(k, v)

    xdgr = env.get("XDG_RUNTIME_DIR")
    wl = env.get("WAYLAND_DISPLAY")
    sock = _wayland_socket()
    if sock and not wl:
        xdgr, wl = sock
        env["XDG_RUNTIME_DIR"] = xdgr
        env["WAYLAND_DISPLAY"] = wl
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"

    if wl or env.get("XDG_SESSION_TYPE") == "wayland":
        session = "wayland"
    elif os.environ.get("DISPLAY") or env.get("DISPLAY"):
        session = "x11" if not wl else "xwayland"
    else:
        session = "none"
    return session, env


_ROT = {"normal": 0, "left": 90, "inverted": 180, "right": 270,
        "90": 90, "180": 180, "270": 270}


def _parse_wlr_randr(text):
    """Parse wlr-randr output into per-output dicts with effective geometry.

        HDMI-A-1
        Enabled: yes
        Modes:
          1024x600 px, 59.993000 Hz (preferred, current)
        Position: 0,0
        Transform: 270
        Scale: 1.000000
    """
    outputs = {}
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Enabled:"):
            pass
        m = re.match(r"^([A-Za-z][\w.-]*)$", s)
        if m and not s.startswith(("Enabled", "Modes", "Position",
                                  "Transform", "Scale", "Adaptive")):
            cur = m.group(1)
            outputs[cur] = {}
            continue
        if cur is None:
            continue
        out = outputs[cur]
        if s.startswith("Enabled:"):
            out["enabled"] = s.split(":", 1)[1].strip() == "yes"
        elif "px," in s and "Hz" in s:
            mm = re.match(r"(\d+)x(\d+)\s*px,\s*([\d.]+)\s*Hz\s*(.*)", s)
            if mm:
                flags = mm.group(4)
                out["native_width"] = int(mm.group(1))
                out["native_height"] = int(mm.group(2))
                out["refresh_hz"] = float(mm.group(3))
                if "current" in flags or "preferred" in flags:
                    out["current"] = True
        elif s.startswith("Transform:"):
            out["transform"] = s.split(":", 1)[1].strip()
        elif s.startswith("Scale:"):
            try:
                out["scale"] = float(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("Position:"):
            out["position"] = s.split(":", 1)[1].strip()
    for name, out in outputs.items():
        tw, th = out.get("native_width"), out.get("native_height")
        deg = _ROT.get(str(out.get("transform", "normal")).lower(), 0)
        if tw and th:
            if deg in (90, 270):
                out["width"], out["height"] = th, tw
            else:
                out["width"], out["height"] = tw, th
            sc = out.get("scale") or 1.0
            out["width"] = round(out["width"] / sc)
            out["height"] = round(out["height"] / sc)
        out["rotation_degrees"] = deg
    return outputs


def _parse_xrandr(text):
    """Parse `xrandr --query` output. The connected line carries the
    EFFECTIVE geometry (WxH+X+Y + rotation word); mode lines carry NATIVE
    modes. `Screen 0: ... current W x H` is the effective framebuffer."""
    info = {}
    m = re.search(r"current\s+(\d+)\s+x\s+(\d+)", text)
    if m:
        info["screen_w"], info["screen_h"] = int(m.group(1)), int(m.group(2))
    for line in text.splitlines():
        m = re.search(r"^(\S+)\s+connected\s+(?:primary\s+)?"
                      r"(\d+)x(\d+)\+(\d+)\+(\d+)"
                      r"(?:\s+(left|right|inverted|normal))?",
                      line)
        if m:
            info.update(
                output=m.group(1),
                width=int(m.group(2)), height=int(m.group(3)),
                rotation=m.group(6) or "normal")
    for line in text.splitlines():
        m = re.match(r"\s+(\d+)x(\d+)\s+([\d.]+)\*", line)
        if m:
            info.setdefault("native_width", int(m.group(1)))
            info.setdefault("native_height", int(m.group(2)))
            info.setdefault("refresh_hz", float(m.group(3)))
    if "width" not in info and "screen_w" in info:
        info["width"], info["height"] = info["screen_w"], info["screen_h"]
    info["rotation_degrees"] = _ROT.get(info.get("rotation", "normal"), 0)
    return info


def probe_display(display_env=None):
    """Best-effort display detection: session type, effective resolution,
    native mode, rotation, refresh. Prefers the compositor (wlr-randr) under
    Wayland; falls back to xrandr / sysfs. All unmeasured fields are None."""
    info = {
        "session_type": None,       # wayland | x11 | xwayland | none
        "connected": None,
        "width": None, "height": None,        # effective (post-rotation)
        "native_width": None, "native_height": None,
        "rotation_degrees": None,
        "transform": None,
        "scale": None,              # compositor output scale (wlroots)
        "refresh_hz": None,
        "orientation": None,        # landscape|portrait from effective aspect
        "output": None,
        "source": None,
    }
    session, env = session_env(display_env)
    info["session_type"] = session

    # wlr-randr (wlroots: labwc, wayfire, sway) — compositor-aware, Wayland only
    if session in ("wayland", "xwayland", "none") and shutil.which("wlr-randr"):
        try:
            r = subprocess.run(["wlr-randr"], env=env, capture_output=True,
                               text=True, timeout=5)
            if r.returncode == 0:
                outputs = _parse_wlr_randr(r.stdout)
                for name, out in outputs.items():
                    if out.get("enabled") and out.get("width"):
                        info.update(
                            connected=True, output=name,
                            width=out["width"], height=out["height"],
                            native_width=out.get("native_width"),
                            native_height=out.get("native_height"),
                            rotation_degrees=out.get("rotation_degrees"),
                            transform=out.get("transform"),
                            scale=out.get("scale"),
                            refresh_hz=out.get("refresh_hz"),
                            source="wlr-randr")
                        break
        except (subprocess.SubprocessError, OSError):
            pass

    # xrandr (X11 / XWayland)
    if info["width"] is None and shutil.which("xrandr"):
        try:
            r = subprocess.run(["xrandr", "--query"], env=env,
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                parsed = _parse_xrandr(r.stdout)
                if parsed.get("width"):
                    info.update(
                        connected=True,
                        output=parsed.get("output"),
                        width=parsed["width"], height=parsed["height"],
                        native_width=parsed.get("native_width"),
                        native_height=parsed.get("native_height"),
                        rotation_degrees=parsed.get("rotation_degrees"),
                        transform=parsed.get("rotation"),
                        refresh_hz=parsed.get("refresh_hz"),
                        source="xrandr")
        except (subprocess.SubprocessError, OSError):
            pass

    # /sys/class/drm fallback — native mode only, no rotation info
    if info["width"] is None:
        try:
            for entry in sorted(os.listdir("/sys/class/drm")):
                modes = f"/sys/class/drm/{entry}/modes"
                status = f"/sys/class/drm/{entry}/status"
                if os.path.exists(modes) and os.path.exists(status):
                    if _read(status).strip() == "connected":
                        first = _read(modes).split()[0]
                        w, h = first.split("x")
                        info.update(width=int(w), height=int(h),
                                    native_width=int(w), native_height=int(h),
                                    connected=True, output=entry,
                                    source=f"sysfs:{entry}")
                        break
        except (OSError, ValueError, IndexError):
            pass

    if info["width"] and info["height"]:
        info["orientation"] = ("portrait" if info["height"] > info["width"]
                               else "landscape")
    return info


def collect(media_dir="."):
    try:
        usage = shutil.disk_usage(media_dir)
        free_mb = round(usage.free / 1024 / 1024)
    except OSError:
        free_mb = None
    return {
        "uptime_sec": round(time.time() - _started, 1),
        "cpu_percent": _cpu_percent(),
        "memory_percent": _mem_percent(),
        "cpu_temp_c": _cpu_temp(),
        "storage_free_mb": free_mb,
        "platform": os.name,
        "pi_model": _pi_model(),
        "os_version": _os_version(),
        "throttled": _throttled(),
    }
