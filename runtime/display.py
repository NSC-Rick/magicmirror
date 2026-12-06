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
    for key in ("fullscreen", "hide_cursor", "persistent_underlay"):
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


def canvas_geometry(mode, vid_w, vid_h, disp_w, disp_h,
                    scale_percent=100, offset_x=0, offset_y=0):
    """Position content inside a display-proportional canvas, in video px.

    The canvas maps 1:1 onto the fullscreen surface — the window never
    moves; content is placed at its centered position + offsets. Pixels
    beyond the canvas edge are CROPPED (crop{}), margins inside are
    PADDED black (croppadd{}). Offsets are display px: +x right, +y down.

    This replaces the old doubled-pad trick (pad-only, relied on VLC
    re-centering, silently wrong scale and unable to crop overflow):
    Y+100 now shifts content down exactly 100 display px with black
    behind — not a 2x pad whose scale/position depended on re-centering.
    """
    f = compute_scale(mode, vid_w, vid_h, disp_w, disp_h, scale_percent)
    out = {"scale": f, "aspect": None, "crop": {}, "pad": {},
           "canvas": None, "content_rect": None, "filter": "",
           "applied": False}
    if not f or not disp_w or not disp_h:
        return out
    if mode == "stretch":
        out["aspect"] = f"{disp_w}:{disp_h}"
    cw, ch = disp_w / f, disp_h / f            # canvas in video px
    cx = (disp_w - vid_w * f) / 2 + offset_x   # content origin, disp px
    cy = (disp_h - vid_h * f) / 2 + offset_y
    cx = min(max(cx, -vid_w * f + 1), disp_w - 1)  # keep ≥1px on canvas
    cy = min(max(cy, -vid_h * f + 1), disp_h - 1)
    vx, vy = cx / f, cy / f                    # content origin, video px
    crop, pad = {}, {}
    (crop.__setitem__("cropleft", int(round(-vx))) if vx < 0
     else pad.__setitem__("paddleft", int(round(vx))))
    (crop.__setitem__("croptop", int(round(-vy))) if vy < 0
     else pad.__setitem__("paddtop", int(round(vy))))
    right, bot = vx + vid_w, vy + vid_h
    (crop.__setitem__("cropright", int(round(right - cw))) if right > cw
     else pad.__setitem__("paddright", int(round(cw - right))))
    (crop.__setitem__("cropbottom", int(round(bot - ch))) if bot > ch
     else pad.__setitem__("paddbottom", int(round(ch - bot))))
    parts = []
    crop = {k: v for k, v in crop.items() if v}
    pad = {k: v for k, v in pad.items() if v}
    if crop:
        parts.append("crop{" + ",".join(
            f"{k}={v}" for k, v in crop.items()) + "}")
    if pad:
        parts.append("croppadd{" + ",".join(
            f"{k}={v}" for k, v in pad.items()) + "}")
    out.update(crop=crop, pad=pad, canvas=[round(cw), round(ch)],
               content_rect=[round(cx), round(cy),
                             round(vid_w * f), round(vid_h * f)],
               filter=":".join(parts), applied=True)
    return out


def render_geometry(mode, vid_w, vid_h, disp_w, disp_h,
                    scale_percent=100, offset_x=0, offset_y=0):
    """Everything the backend needs to apply a calibration to a clip:

    returns {"scale", "aspect", "pads", "crop", "canvas", "content_rect",
             "filter", "displayed", "applied"}
    - fit/fill: scale=f, aspect=None
    - stretch:  scale=None (autoscale) + forced output aspect = display AR
    - crop/pad: crop{} + croppadd{} video-px filter spec realizing offsets
    - applied:  False when there is nothing meaningful to apply (no dims)
    """
    g = canvas_geometry(mode, vid_w, vid_h, disp_w, disp_h,
                        scale_percent, offset_x, offset_y)
    out = {"scale": g["scale"], "aspect": g["aspect"],
           "pads": {k: v for k, v in g["pad"].items() if v},
           "crop": {k: v for k, v in g["crop"].items() if v},
           "canvas": g["canvas"], "content_rect": g["content_rect"],
           "filter": g["filter"], "displayed": None,
           "applied": g["applied"]}
    if g["scale"]:
        out["displayed"] = {"w": round(vid_w * g["scale"]),
                            "h": round(vid_h * g["scale"])}
    return out


# ---------------------------------------------------------------------------
# PNG generation + validation (pure zlib — no image library required)
# ---------------------------------------------------------------------------

import struct  # noqa: E402
import zlib    # noqa: E402


def _png_chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data +
            struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def encode_png(width, height, rgb_rows):
    """Encode an 8-bit RGB PNG. rgb_rows: iterable of `height` bytestrings,
    each exactly width*3 bytes."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(row) for row in rgb_rows)
    return (sig + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"IDAT", zlib.compress(raw, 6)) +
            _png_chunk(b"IEND", b""))


def solid_png(width, height, rgb=(0, 0, 0)):
    row = bytes(rgb) * width
    return encode_png(width, height, [row] * height)


def black_png_bytes(width=64, height=64):
    return solid_png(width, height, (0, 0, 0))


def validate_png(data):
    """Decode (not just sniff) a PNG: signature, chunk CRCs, IDAT inflate,
    scanline length check. Returns (ok, info_dict)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        return False, {"reason": "too small"}
    if bytes(data[:8]) != b"\x89PNG\r\n\x1a\n":
        return False, {"reason": "bad signature"}
    pos, idat = 8, bytearray()
    info = {"width": None, "height": None}
    try:
        while pos + 8 <= len(data):
            ln, typ = struct.unpack(">I4s", bytes(data[pos:pos + 8]))
            body = bytes(data[pos + 8:pos + 8 + ln])
            crc = struct.unpack(">I", bytes(data[pos + 8 + ln:pos + 12 + ln]))[0]
            if zlib.crc32(typ + body) & 0xFFFFFFFF != crc:
                return False, {"reason": f"CRC mismatch in {typ!r}"}
            if typ == b"IHDR":
                (info["width"], info["height"], info["bit_depth"],
                 info["color_type"]) = struct.unpack(">IIBB", body[:10])
            elif typ == b"IDAT":
                idat += body
            elif typ == b"IEND":
                break
            pos += 12 + ln
        raw = zlib.decompress(bytes(idat))
    except Exception as e:
        return False, {"reason": f"decode failed: {e}"}
    w, h = info["width"], info["height"]
    if w and h:
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(info["color_type"], 3)
        expected = h * ((w * channels * info["bit_depth"] + 7) // 8 + 1)
        if len(raw) != expected:
            return False, {"reason": f"scanlines {len(raw)} != {expected}"}
    return True, info


# -- test pattern --------------------------------------------------------------

# 3x5 bitmap font for digits + 'x' (resolution readout on the test pattern)
_FONT = {
    "0": (0b111, 0b101, 0b101, 0b101, 0b111),
    "1": (0b010, 0b110, 0b010, 0b010, 0b111),
    "2": (0b111, 0b001, 0b111, 0b100, 0b111),
    "3": (0b111, 0b001, 0b111, 0b001, 0b111),
    "4": (0b101, 0b101, 0b111, 0b001, 0b001),
    "5": (0b111, 0b100, 0b111, 0b001, 0b111),
    "6": (0b111, 0b100, 0b111, 0b101, 0b111),
    "7": (0b111, 0b001, 0b010, 0b010, 0b010),
    "8": (0b111, 0b101, 0b111, 0b101, 0b111),
    "9": (0b111, 0b101, 0b111, 0b001, 0b111),
    "x": (0b000, 0b101, 0b010, 0b101, 0b000),
    " ": (0, 0, 0, 0, 0),
}


def _canvas(w, h, rgb=(0, 0, 0)):
    return [bytearray(rgb * w) for _ in range(h)]


def _px(cv, x, y, rgb):
    if 0 <= y < len(cv) and 0 <= x < len(cv[0]) // 3:
        cv[y][x * 3:x * 3 + 3] = bytes(rgb)


def _rect(cv, x0, y0, x1, y1, rgb, thickness=1):
    for t in range(thickness):
        for x in range(x0 + t, x1 - t):
            _px(cv, x, y0 + t, rgb)
            _px(cv, x, y1 - 1 - t, rgb)
        for y in range(y0 + t, y1 - t):
            _px(cv, x0 + t, y, rgb)
            _px(cv, x1 - 1 - t, y, rgb)


def _hline(cv, x0, x1, y, rgb, dash=0):
    for x in range(x0, x1):
        if dash and (x // dash) % 2:
            continue
        _px(cv, x, y, rgb)


def _vline(cv, y0, y1, x, rgb, dash=0):
    for y in range(y0, y1):
        if dash and (y // dash) % 2:
            continue
        _px(cv, x, y, rgb)


def _text(cv, x, y, s, rgb, scale=3):
    cx = x
    for ch in s:
        glyph = _FONT.get(ch, _FONT[" "])
        for row_i, row in enumerate(glyph):
            for col in range(3):
                if row & (0b100 >> col):
                    for dy in range(scale):
                        for dx in range(scale):
                            _px(cv, cx + col * scale + dx,
                                y + row_i * scale + dy, rgb)
        cx += 4 * scale


def calibration_pattern_png(width, height):
    """Calibration test pattern sized to the effective display:
    border, crosshair + centerlines, corner brackets, 5% safe-area outline,
    up arrow at top-center, resolution readout."""
    w, h = int(width), int(height)
    cv = _canvas(w, h)
    white, gray, cyan, green = (200, 200, 200), (90, 90, 90), (0, 190, 200), (0, 170, 90)
    _rect(cv, 0, 0, w, h, white, thickness=2)                       # boundary
    m = max(4, int(min(w, h) * 0.05))                             # safe area
    _rect(cv, m, m, w - m, h - m, gray, thickness=1)                # safe area
    _hline(cv, m, w - m, h // 2, gray, dash=8)                      # centerlines
    _vline(cv, m, h - m, w // 2, gray, dash=8)
    cx, cy = w // 2, h // 2                                       # crosshair
    _hline(cv, cx - 12, cx + 13, cy, cyan); _hline(cv, cx - 12, cx + 13, cy - 1, cyan)
    _vline(cv, cy - 12, cy + 13, cx, cyan); _vline(cv, cy - 12, cy + 13, cx - 1, cyan)
    arm = max(12, min(w, h) // 20)                                # corner brackets
    for bx, by, sx, sy in ((0, 0, 1, 1), (w - 1, 0, -1, 1),
                           (0, h - 1, 1, -1), (w - 1, h - 1, -1, -1)):
        _hline(cv, min(bx, bx + sx * arm), max(bx, bx + sx * arm) + 1, by, green)
        _vline(cv, min(by, by + sy * arm), max(by, by + sy * arm) + 1, bx, green)
    ax, ay = cx, m + 8                                            # up arrow
    for i in range(10):
        _hline(cv, ax - i, ax + i + 1, ay + i, white)
    _vline(cv, ay + 4, ay + 22, ax, white)
    _text(cv, cx - len(f"{w}x{h}") * 6, h - m - 24, f"{w}x{h}", cyan, scale=3)
    rows = [bytes(r) for r in cv]
    return encode_png(w, h, rows)
