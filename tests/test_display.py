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
    assert cfg["offset_x"] == -500 and cfg["offset_y"] == 500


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
