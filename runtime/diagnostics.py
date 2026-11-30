"""System diagnostics — psutil when present, /proc fallbacks on Linux."""

import os
import shutil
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
    }
