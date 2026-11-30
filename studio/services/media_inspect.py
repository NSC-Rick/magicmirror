"""Media inspection via FFprobe (when available).

Gracefully degrades: if ffprobe is not installed, returns empty metadata and
the asset is still usable — inspection is enrichment, not a gate.
"""

import json
import shutil
import subprocess


def ffprobe_available():
    return shutil.which("ffprobe") is not None


def _frame_rate(rate_str):
    """'24/1' or '30000/1001' → float fps."""
    try:
        num, den = (rate_str or "0/1").split("/")
        return round(int(num) / max(1, int(den)), 2) or None
    except (ValueError, AttributeError):
        return None


def inspect(path):
    """Return dict: duration_sec, width, height, orientation, has_audio,
    codec, audio_codec, frame_rate, aspect_ratio."""
    meta = {
        "duration_sec": None,
        "width": None,
        "height": None,
        "orientation": "",
        "has_audio": False,
        "codec": "",
        "audio_codec": "",
        "frame_rate": None,
        "aspect_ratio": "",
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
            meta["codec"] = stream.get("codec_name", "")
            meta["frame_rate"] = _frame_rate(stream.get("avg_frame_rate"))
            if stream.get("display_aspect_ratio"):
                meta["aspect_ratio"] = stream["display_aspect_ratio"]
            if meta["width"] and meta["height"]:
                meta["orientation"] = (
                    "portrait" if meta["height"] > meta["width"] else "landscape"
                )
                if not meta["aspect_ratio"]:
                    from math import gcd
                    g = gcd(meta["width"], meta["height"])
                    meta["aspect_ratio"] = \
                        f"{meta['width']//g}:{meta['height']//g}"
        elif codec == "audio":
            meta["has_audio"] = True
            meta["audio_codec"] = stream.get("codec_name", "")
    return meta
