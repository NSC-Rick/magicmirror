"""Remote display preview — capture the compositor/framebuffer.

Capture strategy (in order):
  1. grim           — Wayland compositor capture (wlroots: labwc/wayfire)
  2. import         — ImageMagick X11 root window (real X11 sessions only)
  3. ffmpeg x11grab — X11 fallback

Session discovery is shared with diagnostics.session_env(): the runtime may
be launched via SSH with no session env vars, so we probe
/run/user/*/wayland-* sockets and set WAYLAND_DISPLAY/XDG_RUNTIME_DIR for
the capture subprocess.

Honesty rule: under Wayland, only grim sees the real composited frame —
an X11 (XWayland) root-window capture does NOT contain Wayland surfaces and
would return a misleading image, so on a Wayland session X11 tools are not
tried. Hardware-decoded video may still render to a plane the compositor
can't composite — the `warning` field reports that possibility.
"""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import diagnostics


class ScreenshotUnavailable(Exception):
    def __init__(self, reason, tried):
        super().__init__(reason)
        self.tried = tried


def _run(cmd, env, timeout=8):
    return subprocess.run(cmd, env=env, capture_output=True, timeout=timeout)


def _capture_to_file(tool, args, env, tmp):
    try:
        r = _run([tool] + args + [tmp], env)
        if r.returncode == 0 and Path(tmp).stat().st_size > 0:
            return Path(tmp).read_bytes(), None
        err = (r.stderr or b"").decode(errors="replace").strip()
        return None, err or f"{tool} exited {r.returncode}"
    except (subprocess.SubprocessError, OSError) as e:
        return None, str(e)


def capture(display_env=None):
    """Return (png_bytes, meta). Raises ScreenshotUnavailable."""
    session, env = diagnostics.session_env(display_env)
    tried = []

    if session in ("wayland", "xwayland"):
        if shutil.which("grim"):
            tried.append("grim")
            with tempfile.NamedTemporaryFile(suffix=".png",
                                             delete=False) as tf:
                tmp = tf.name
            try:
                data, err = _capture_to_file("grim", [], env, tmp)
                if data:
                    return data, {
                        "method": "grim", "session": session,
                        "timestamp": time.time(),
                        "warning": ("Wayland compositor capture; "
                                    "hardware-decoded video planes may "
                                    "appear black")}
                last_err = err
            finally:
                Path(tmp).unlink(missing_ok=True)
            raise ScreenshotUnavailable(
                f"grim failed: {last_err}", tried)
        raise ScreenshotUnavailable(
            "Wayland session but grim is not installed "
            "(sudo apt install grim); X11 capture tools cannot see "
            "Wayland surfaces and are not tried",
            tried or ["grim (missing)"])

    # X11 session (or no session detected — DISPLAY may still work)
    env.setdefault("DISPLAY", ":0")
    last_err = None
    if shutil.which("import"):
        tried.append("import (imagemagick)")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = tf.name
        try:
            data, err = _capture_to_file(
                "import", ["-window", "root"], env, tmp)
            if data:
                return data, {
                    "method": "import", "session": session,
                    "timestamp": time.time(),
                    "warning": ("X11 root-window capture; hardware video "
                                "planes may be absent")}
            last_err = err
        finally:
            Path(tmp).unlink(missing_ok=True)

    if shutil.which("ffmpeg"):
        tried.append("ffmpeg x11grab")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = tf.name
        try:
            data, err = _capture_to_file(
                "ffmpeg", ["-y", "-f", "x11grab", "-frames:v", "1",
                           "-i", env["DISPLAY"]], env, tmp)
            if data:
                return data, {
                    "method": "ffmpeg-x11grab", "session": session,
                    "timestamp": time.time(),
                    "warning": ("X11 capture; hardware video planes may "
                                "be absent")}
            last_err = err
        finally:
            Path(tmp).unlink(missing_ok=True)

    raise ScreenshotUnavailable(
        f"no usable screenshot tool for session '{session}'"
        + (f" (last: {last_err})" if last_err else "")
        + " — install grim (Wayland) or imagemagick/ffmpeg (X11)",
        tried)
