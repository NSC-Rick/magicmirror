"""Remote display preview — capture the compositor/framebuffer.

Capture strategy (in order):
  1. grim         — Wayland (wlroots compositors: labwc/wayfire)
  2. import       — ImageMagick X11 root window (X11 / XWayland sessions)
  3. ffmpeg x11grab — X11 fallback

Honesty rule: hardware-decoded video may render to a DRM overlay that the
compositor can't composite into the capture — screenshots can show black or
missing video pixels. The response always reports `method` and a `warning`
field describing that limitation so Studio never displays misleading output.
"""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


class ScreenshotUnavailable(Exception):
    def __init__(self, reason, tried):
        super().__init__(reason)
        self.tried = tried


def _run(cmd, env, timeout=8):
    return subprocess.run(cmd, env=env, capture_output=True,
                          timeout=timeout)


def capture(display_env=None):
    """Return (png_bytes, meta). Raises ScreenshotUnavailable."""
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (display_env or {}).items()})
    tried = []
    warning = None
    wayland = bool(env.get("WAYLAND_DISPLAY")) or \
        env.get("XDG_SESSION_TYPE") == "wayland"

    if wayland and shutil.which("grim"):
        tried.append("grim")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = tf.name
        try:
            r = _run(["grim", tmp], env)
            if r.returncode == 0 and Path(tmp).stat().st_size > 0:
                warning = ("Wayland compositor capture; hardware-decoded "
                           "video surfaces may appear black")
                return Path(tmp).read_bytes(), {
                    "method": "grim", "timestamp": time.time(),
                    "warning": warning}
        except (subprocess.SubprocessError, OSError):
            pass
        finally:
            Path(tmp).unlink(missing_ok=True)

    env.setdefault("DISPLAY", ":0")
    if shutil.which("import"):
        tried.append("import (imagemagick)")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = tf.name
        try:
            r = _run(["import", "-window", "root", tmp], env)
            if r.returncode == 0 and Path(tmp).stat().st_size > 0:
                warning = ("X11 root-window capture via XWayland; "
                           "hardware video planes may be absent")
                return Path(tmp).read_bytes(), {
                    "method": "import", "timestamp": time.time(),
                    "warning": warning}
        except (subprocess.SubprocessError, OSError):
            pass
        finally:
            Path(tmp).unlink(missing_ok=True)

    if shutil.which("ffmpeg"):
        tried.append("ffmpeg x11grab")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = tf.name
        try:
            r = _run(["ffmpeg", "-y", "-f", "x11grab", "-frames:v", "1",
                      "-i", env["DISPLAY"], tmp], env, timeout=12)
            if r.returncode == 0 and Path(tmp).stat().st_size > 0:
                return Path(tmp).read_bytes(), {
                    "method": "ffmpeg-x11grab", "timestamp": time.time(),
                    "warning": warning or
                    "X11 capture; hardware video planes may be absent"}
        except (subprocess.SubprocessError, OSError):
            pass
        finally:
            Path(tmp).unlink(missing_ok=True)

    raise ScreenshotUnavailable(
        "no usable screenshot tool (install grim on Wayland or "
        "imagemagick/ffmpeg on X11)", tried)
