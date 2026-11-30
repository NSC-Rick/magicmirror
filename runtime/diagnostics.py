"""System + display diagnostics — psutil when present, /proc//sys fallbacks.

Values that cannot be measured are reported as None with a `supported: false`
flag rather than being faked — Studio distinguishes measured/unavailable.
"""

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


def probe_display():
    """Best-effort display detection: session type, resolution, refresh,
    orientation. Returns dict; unknown fields are None."""
    info = {
        "session_type": None,       # wayland | x11 | none | unknown
        "connected": None,
        "width": None, "height": None,
        "refresh_hz": None,
        "orientation": None,        # landscape|portrait from aspect
        "source": None,
    }
    env = os.environ
    if env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE") == "wayland":
        info["session_type"] = "wayland"
    elif env.get("DISPLAY"):
        info["session_type"] = "x11"
    else:
        info["session_type"] = "unknown"

    # wlr-randr (wlroots compositors: labwc, wayfire, sway)
    if shutil.which("wlr-randr") and info["session_type"] in ("wayland", "unknown"):
        try:
            out = subprocess.run(["wlr-randr"], capture_output=True,
                                 text=True, timeout=5).stdout
            m = re.search(r"(\d+)x(\d+)\s+px,\s+([\d.]+)\s*Hz", out)
            if m:
                info.update(width=int(m.group(1)), height=int(m.group(2)),
                            refresh_hz=float(m.group(3)),
                            connected=True, source="wlr-randr")
        except (subprocess.SubprocessError, ValueError):
            pass

    # xrandr (X11 / XWayland)
    if info["width"] is None and shutil.which("xrandr"):
        try:
            env = dict(os.environ); env.setdefault("DISPLAY", ":0")
            out = subprocess.run(["xrandr", "--query"], env=env,
                                 capture_output=True, text=True,
                                 timeout=5).stdout
            m = re.search(r"connected.*?(\d+)x(\d+)\+0\+0.*?\*\s*([\d.]+)",
                          out, re.S)
            if not m:
                m2 = re.search(r"\s(\d+)x(\d+)\s+([\d.]+)\*", out)
                if m2:
                    info.update(width=int(m2.group(1)),
                                height=int(m2.group(2)),
                                refresh_hz=float(m2.group(3)),
                                connected=True, source="xrandr")
            else:
                info.update(width=int(m.group(1)), height=int(m.group(2)),
                            refresh_hz=float(m.group(3)),
                            connected=True, source="xrandr")
        except (subprocess.SubprocessError, ValueError):
            pass

    # /sys/class/drm fallback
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
                                    connected=True,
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
