"""Media inspection via FFprobe (when available).

Gracefully degrades: if ffprobe is not installed, returns empty metadata and
the asset is still usable — inspection is enrichment, not a gate.
"""

import json
import shutil
import subprocess


def ffprobe_available():
    return shutil.which("ffprobe") is not None


def inspect(path):
    """Return dict: duration_sec, width, height, orientation, has_audio."""
    meta = {
        "duration_sec": None,
        "width": None,
        "height": None,
        "orientation": "",
        "has_audio": False,
    }
    if not ffprobe_available():
        return meta
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            capture_output=True, text=True, timeout=20,
        )
        data = json.loads(out.stdout or "{}")
    except (subprocess.SubprocessError, ValueError, OSError):
        return meta

    try:
        meta["duration_sec"] = float(data.get("format", {}).get("duration", 0)) or None
    except (TypeError, ValueError):
        pass

    for stream in data.get("streams", []):
        codec = stream.get("codec_type")
        if codec == "video":
            meta["width"] = stream.get("width")
            meta["height"] = stream.get("height")
            if meta["width"] and meta["height"]:
                meta["orientation"] = (
                    "portrait" if meta["height"] > meta["width"] else "landscape"
                )
        elif codec == "audio":
            meta["has_audio"] = True
    return meta
