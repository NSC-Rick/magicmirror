"""Display configuration + scaling mathematics (pure functions, testable).

Scaling model: libvlc `video_set_scale(f)` expresses the ratio of on-screen
pixels to decoded video pixels. We compute `f` from video/display geometry:

  fit     → f = min(dw/vw, dh/vh)     whole video visible, letterboxed
  fill    → f = max(dw/vw, dh/vh)     viewport covered, overflow cropped
  stretch → f = max(dw/vw, dh/vh) + forced output aspect ratio = display AR

Character scale % multiplies f. Pixel offsets are realized via the VLC
`croppadd` video filter (black padding added in *video-pixel* units before
scaling), so display-pixel offsets are divided by f. Where video dimensions
are unknown (asset metadata absent), offsets are skipped and reported.
"""

from shared import constants as C


def validate_display_config(cfg):
    """Normalize + validate a display config dict.

    Returns (config, problems). Unknown keys are dropped; out-of-range
    numbers are clamped into DISPLAY_LIMITS; bad enums are flagged.
    """
    out = dict(C.DISPLAY_DEFAULTS)
    problems = []
    if not isinstance(cfg, dict):
        return out, ["display config must be an object"]

    if "scaling_mode" in cfg:
        if cfg["scaling_mode"] in C.SCALING_MODES:
            out["scaling_mode"] = cfg["scaling_mode"]
        else:
            problems.append(f"invalid scaling_mode '{cfg['scaling_mode']}'")
    if "orientation_degrees" in cfg:
        try:
            deg = int(cfg["orientation_degrees"])
            if deg in C.ORIENTATION_DEGREES:
                out["orientation_degrees"] = deg
            else:
                problems.append("orientation_degrees must be 0/90/180/270")
        except (TypeError, ValueError):
            problems.append("orientation_degrees must be an integer")
    for key in ("scale_percent", "offset_x", "offset_y"):
        if key in cfg:
            lo, hi = C.DISPLAY_LIMITS[key]
            try:
                out[key] = max(lo, min(hi, int(cfg[key])))
            except (TypeError, ValueError):
                problems.append(f"{key} must be an integer")
    for key in ("fullscreen", "hide_cursor"):
        if key in cfg:
            out[key] = bool(cfg[key])
    if "background_color" in cfg:
        v = str(cfg["background_color"])
        if v.startswith("#") and len(v) in (4, 7):
            out["background_color"] = v
        else:
            problems.append("background_color must be #rgb or #rrggbb")
    if "transition" in cfg:
        if cfg["transition"] in C.TRANSITION_TYPES:
            out["transition"] = cfg["transition"]
        else:
            problems.append(f"invalid transition '{cfg['transition']}'")
    return out, problems


def compute_scale(mode, vid_w, vid_h, disp_w, disp_h, scale_percent=100):
    """Return libvlc scale factor f for the given mode, or None if
    dimensions are insufficient (caller should fall back to autoscale)."""
    if not all([vid_w, vid_h, disp_w, disp_h]):
        return None
    fx, fy = disp_w / vid_w, disp_h / vid_h
    if mode == "fill":
        base = max(fx, fy)
    elif mode == "stretch":
        base = max(fx, fy)  # combined with forced aspect ratio = stretch
    else:  # fit (default)
        base = min(fx, fy)
    return base * (scale_percent / 100.0)


def compute_padding(offset_x, offset_y, scale_factor):
    """Translate display-pixel offsets into croppadd padd* video pixels.

    Positive offset_x shifts content right (pad left); positive offset_y
    shifts content down (pad top). Returns dict of croppadd params.
    """
    pads = {"paddleft": 0, "paddright": 0, "paddtop": 0, "paddbottom": 0}
    if not scale_factor or scale_factor <= 0:
        return pads
    vx, vy = offset_x / scale_factor, offset_y / scale_factor
    if vx > 0:
        pads["paddleft"] = int(round(vx))
    elif vx < 0:
        pads["paddright"] = int(round(-vx))
    if vy > 0:
        pads["paddtop"] = int(round(vy))
    elif vy < 0:
        pads["paddbottom"] = int(round(-vy))
    return pads


def cropped_size(mode, vid_w, vid_h, disp_w, disp_h):
    """Visible video pixel region after scaling — used for preview math and
    diagnostics (what part of the source is actually on screen)."""
    f = compute_scale(mode, vid_w, vid_h, disp_w, disp_h, 100)
    if not f:
        return None
    shown_w = min(vid_w, disp_w / f)
    shown_h = min(vid_h, disp_h / f)
    return {
        "scale_factor": round(f, 4),
        "displayed_w": round(vid_w * f),
        "displayed_h": round(vid_h * f),
        "cropped_w": round(vid_w - shown_w),
        "cropped_h": round(vid_h - shown_h),
    }
