"""Display config validation + scaling math."""

from runtime.display import (compute_scale, compute_padding, cropped_size,
                             validate_display_config)


def test_validate_defaults():
    cfg, problems = validate_display_config({})
    assert not problems
    assert cfg["scaling_mode"] == "fit"
    assert cfg["scale_percent"] == 100
    assert cfg["hide_cursor"] is True


def test_validate_clamps_ranges():
    cfg, problems = validate_display_config(
        {"scale_percent": 500, "offset_x": -9999, "offset_y": 9999})
    assert cfg["scale_percent"] == 150
    # no display dims -> absolute sanity fallback bound
    assert cfg["offset_x"] == -8192 and cfg["offset_y"] == 8192


def test_validate_dynamic_offset_limits():
    """Offset bounds follow the logical display dims: a 1080x1920 portrait
    display accepts ±1080 X / ±1920 Y, clamping only beyond that."""
    disp = {"w": 1080, "h": 1920}
    cfg, problems = validate_display_config(
        {"offset_x": 1080, "offset_y": -1920}, disp)
    assert not problems
    assert cfg["offset_x"] == 1080 and cfg["offset_y"] == -1920
    cfg, _ = validate_display_config(
        {"offset_x": 1081, "offset_y": -1921}, disp)
    assert cfg["offset_x"] == 1080 and cfg["offset_y"] == -1920


def test_validate_rejects_bad_values():
    cfg, problems = validate_display_config(
        {"scaling_mode": "bogus", "transition": "warp", "background_color": "red"})
    assert len(problems) == 3


def test_fit_scaling_math():
    # Spec example: 720×1280 video on 600×1024 → factor 0.8 → 576×1024,
    # centered horizontally against black.
    f = compute_scale("fit", 720, 1280, 600, 1024)
    assert abs(f - 0.8) < 0.001
    size = cropped_size("fit", 720, 1280, 600, 1024)
    assert size["displayed_w"] == 576 and size["displayed_h"] == 1024
    assert size["cropped_w"] == 0 and size["cropped_h"] == 0


def test_fill_scaling_math():
    # fill covers: uses the larger factor → crops the vertical overflow
    f = compute_scale("fill", 720, 1280, 600, 1024)
    assert abs(f - 600 / 720) < 0.001
    size = cropped_size("fill", 720, 1280, 600, 1024)
    assert size["displayed_w"] == 600
    assert size["cropped_h"] > 0 and size["cropped_w"] == 0


def test_stretch_scaling_math():
    f = compute_scale("stretch", 720, 1280, 600, 1024)
    assert abs(f - 600 / 720) < 0.001


def test_scale_percent_multiplier():
    f100 = compute_scale("fit", 720, 1280, 600, 1024, 100)
    f150 = compute_scale("fit", 720, 1280, 600, 1024, 150)
    assert abs(f150 / f100 - 1.5) < 0.001


def test_padding_offsets():
    # at scale 0.5, a +100px display offset = 200 video px of left pad
    pads = compute_padding(100, -50, 0.5)
    assert pads == {"paddleft": 200, "paddright": 0,
                    "paddtop": 0, "paddbottom": 100}
    assert compute_padding(0, 0, 0.5) == {k: 0 for k in
        ("paddleft", "paddright", "paddtop", "paddbottom")}


def test_missing_dims_returns_none():
    assert compute_scale("fit", 0, 0, 600, 1024) is None
    assert cropped_size("fit", None, None, 600, 1024) is None


# --------------------------------------------------------------------------
# v0.6.3 — canvas geometry: exact content positioning (crop+pad, not the
# old doubled-pad re-centering trick)
# --------------------------------------------------------------------------
from runtime.display import canvas_geometry, render_geometry


def test_canvas_y_offset_down_commissioning_geometry():
    """The field case: 720×1280 on 1080×1920, fit — Y+100 shifts content
    down exactly 100 display px; bottom edge cropped, top padded black."""
    g = canvas_geometry("fit", 720, 1280, 1080, 1920, offset_y=100)
    assert g["canvas"] == [720, 1280]
    assert g["content_rect"] == [0, 100, 1080, 1920]
    assert g["pad"] == {"paddtop": 67}
    assert g["crop"] == {"cropbottom": 67}
    assert g["filter"] == "crop{cropbottom=67}:croppadd{paddtop=67}"


def test_canvas_y_offset_up():
    g = canvas_geometry("fit", 720, 1280, 1080, 1920, offset_y=-100)
    assert g["content_rect"][1] == -100
    assert g["crop"] == {"croptop": 67}
    assert g["pad"] == {"paddbottom": 67}


def test_canvas_x_offset_right():
    g = canvas_geometry("fit", 720, 1280, 1080, 1920, offset_x=100)
    assert g["content_rect"][0] == 100
    assert g["pad"] == {"paddleft": 67}
    assert g["crop"] == {"cropright": 67}


def test_canvas_zero_offset_is_identity():
    """Content already fills the canvas → no filter, no churn."""
    g = canvas_geometry("fit", 720, 1280, 1080, 1920)
    assert g["filter"] == ""
    assert g["applied"] is True


def test_canvas_letterboxed_content_offsets():
    """Content narrower than the canvas pads BOTH sides (asymmetrically
    after offset) — the canvas absorbs VLC's own letterbox."""
    g = canvas_geometry("fit", 720, 1280, 600, 1024, offset_x=50)
    assert g["pad"]["paddleft"] > 0          # moved right
    assert g["crop"]["cropright"] > 0        # pushed past canvas on right
    assert not g["crop"].get("cropleft")


def test_canvas_scale_and_offset_combined():
    """scale 50% centers 540×960 inside the canvas — offsets move it
    relative to that centered position."""
    g = canvas_geometry("fit", 720, 1280, 1080, 1920, 50,
                        offset_x=60, offset_y=-40)
    x, y, w, h = g["content_rect"]
    assert (w, h) == (540, 960)
    assert x == 60 + (1080 - 540) // 2
    assert y == -40 + (1920 - 960) // 2
    assert g["crop"].get("croptop") is None  # content stays inside canvas


def test_canvas_clamps_offscreen():
    """Offsets can't push the last pixel off-canvas — ≥1px stays inside."""
    g = canvas_geometry("fit", 720, 1280, 1080, 1920, offset_y=-9999)
    assert g["content_rect"][1] > -1920          # ≤1px visible
    assert g["content_rect"][1] + 1920 >= 1
    g2 = canvas_geometry("fit", 720, 1280, 1080, 1920, offset_x=9999)
    assert g2["content_rect"][0] <= 1080 - 1


def test_render_geometry_shape():
    g = render_geometry("fit", 720, 1280, 1080, 1920, offset_y=100)
    assert g["crop"]["cropbottom"] == 67
    assert g["pads"]["paddtop"] == 67
    assert g["content_rect"][1] == 100
    assert "crop{" in g["filter"]


def test_canvas_no_dims_no_apply():
    g = canvas_geometry("fit", 0, 0, 1080, 1920, offset_y=100)
    assert g["applied"] is False and g["filter"] == ""


# ---------------------------------------------------------------------------
# Canvas bake (positioning_mode="bake") — display.py spec + argv
# ---------------------------------------------------------------------------

from runtime.display import (canvas_bake_spec, bake_ffmpeg_args,  # noqa: E402
                             bake_cache_key, ffprobe_dims)


def test_bake_spec_centered_fit():
    # 720x1280 on 1080x1920, fit @100%: fills the canvas exactly.
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 100, 0, 0)
    assert s["canvas"] == [1080, 1920]
    assert (s["sw"], s["sh"]) == (1080, 1920)
    assert (s["x"], s["y"]) == (0, 0)


def test_bake_spec_offset_down_commissioning_geometry():
    # Rick's geometry: 720x1280 asset on 1080x1920, offset_y +100.
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 100, 0, 100)
    assert s["y"] == 100
    assert s["x"] == 0
    assert (s["sw"], s["sh"]) == (1080, 1920)   # content overflows bottom


def test_bake_spec_offset_up_negative_origin():
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 100, 0, -100)
    assert s["y"] == -100   # negative overlay origin — ffmpeg clips


def test_bake_spec_scale_and_offset():
    # 90% of 1080x1920 content centered then +50y
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 90, 0, 50)
    assert s["sw"] == 972 and s["sh"] == 1728   # even dims for yuv420p
    assert s["x"] == (1080 - 972) // 2          # centered horizontally
    assert s["y"] == (1920 - 1728) // 2 + 50


def test_bake_spec_stretch_ignores_aspect():
    s = canvas_bake_spec("stretch", 720, 1280, 1080, 1920, 100, 0, 0)
    assert (s["sw"], s["sh"]) == (1080, 1920)


def test_bake_spec_even_dims_enforced():
    # 1080/720 = 1.5 -> odd intermediate must round to even
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 95, 0, 0)
    assert s["sw"] % 2 == 0 and s["sh"] % 2 == 0


def test_bake_spec_clamped_to_visible():
    # huge offset — at least 1px stays on the canvas
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 100, 9999, 0)
    assert s["x"] <= 1080 - 1
    s = canvas_bake_spec("fit", 720, 1280, 1080, 1920, 100, -9999, 0)
    assert s["x"] >= -s["sw"] + 1


def test_bake_spec_no_dims():
    assert canvas_bake_spec("fit", 0, 0, 1080, 1920) is None
    assert canvas_bake_spec("fit", 720, 1280, 0, 0) is None


def test_bake_ffmpeg_args_video():
    spec = {"sw": 1080, "sh": 1920, "x": 0, "y": 100, "canvas": [1080, 1920]}
    a = bake_ffmpeg_args("in.mp4", "out.mp4", spec)
    assert a[:2] == ["ffmpeg", "-y"]
    fc = a[a.index("-filter_complex") + 1]
    assert "scale=1080:1920" in fc and "overlay=0:100:shortest=1" in fc
    assert "-map" in a and "1:a?" in a       # audio preserved -> mixer works
    assert "libx264" in a and "yuv420p" in a


def test_bake_ffmpeg_args_image_single_frame():
    spec = {"sw": 972, "sh": 1728, "x": 54, "y": 146, "canvas": [1080, 1920]}
    a = bake_ffmpeg_args("in.png", "out.png", spec, is_image=True)
    assert "-frames:v" in a
    fc = a[a.index("-filter_complex") + 1]
    assert "scale=972:1728" in fc and "overlay=54:146" in fc


def test_bake_cache_key_stable_and_sensitive(tmp_path):
    f = tmp_path / "a.mp4"; f.write_bytes(b"x")
    spec = {"sw": 1080, "sh": 1920, "x": 0, "y": 100, "canvas": [1080, 1920]}
    k1 = bake_cache_key(f, spec, "fit", 100, 0, 100)
    assert bake_cache_key(f, spec, "fit", 100, 0, 100) == k1
    assert bake_cache_key(f, spec, "fit", 100, 0, 200) != k1   # offset change
    assert bake_cache_key(f, spec, "fit", 90, 0, 100) != k1    # scale change


def test_ffprobe_dims_parses_stream(monkeypatch):
    import json as _json
    import subprocess
    monkeypatch.setattr("runtime.display.shutil.which", lambda x: "/bin/ffprobe")

    class _R:
        returncode = 0
        stdout = _json.dumps({"streams": [{"width": 720, "height": 1280}]})
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    assert ffprobe_dims("x.mp4") == (720, 1280)


def test_ffprobe_dims_missing_binary(monkeypatch):
    monkeypatch.setattr("runtime.display.shutil.which", lambda x: None)
    assert ffprobe_dims("x.mp4") == (0, 0)


def test_validate_positioning_mode():
    cfg, problems = validate_display_config({"positioning_mode": "bake"})
    assert not problems and cfg["positioning_mode"] == "bake"
    cfg, problems = validate_display_config({"positioning_mode": "nope"})
    assert problems and cfg["positioning_mode"] == "bake"  # default kept


def test_positioning_mode_default_is_bake():
    """New configs default to baked canvas (deterministic pixels).
    An explicit stored value — including 'filter' — always wins."""
    cfg, _ = validate_display_config({})
    assert cfg["positioning_mode"] == "bake"
    cfg, _ = validate_display_config({"seamless_transitions": True})
    assert cfg["positioning_mode"] == "bake"
    cfg, _ = validate_display_config({"positioning_mode": "filter"})
    assert cfg["positioning_mode"] == "filter"
