"""Lighting Lab seed — initial zones, perimeter segments, character
palettes and example scenes. Idempotent: runs every startup, creates only
missing records. All seeded values are editable."""
from .extensions import db
from .models import (Character, CharacterLightingProfile, LightingPreset,
                     LightingScene, LightingSegment, LightingZone)


PERIMETER_ID = "zone-perimeter"
MAGIC_ID = "zone-magic"

# 60-LED perimeter, wired top-left running clockwise:
# top 0-14 | right 15-29 | bottom 30-44 | left 45-59
PERIMETER_SEGMENTS = [
    ("seg-top", "Top", 0, 14),
    ("seg-right", "Right", 15, 29),
    ("seg-bottom", "Bottom", 30, 44),
    ("seg-left", "Left", 45, 59),
    ("seg-entire", "Entire Perimeter", 0, 59),
]

PALETTES = {
    "santa": {
        "primary": "#EAB85E", "secondary": "#FFF0C7",
        "accents": ["#B82D36", "#2E754A"],
        "palette": ["#EAB85E", "#FFF0C7", "#B82D36", "#2E754A"],
    },
    "persophany": {
        "primary": "#8B5CF6", "secondary": "#CF83FF",
        "accents": ["#3545B5", "#C9A6FF"],
        "palette": ["#8B5CF6", "#CF83FF", "#3545B5", "#C9A6FF"],
    },
    "orion": {
        "primary": "#00D4FF", "secondary": "#2865DC",
        "accents": ["#A4F6FF", "#FFFFFF"],
        "palette": ["#00D4FF", "#2865DC", "#A4F6FF", "#FFFFFF"],
    },
}


def _comp(effect, target, params=None, delay=0, dur=0, repeat=False,
          kind="zone"):
    return {"preset_id": "", "effect_type": effect, "target_kind": kind,
            "target_id": target, "params": params or {},
            "delay_ms": delay, "duration_ms": dur, "transition_ms": 0,
            "repeat": repeat}


def seed_lighting():
    """Create initial Lighting Lab records (idempotent)."""
    if not db.session.get(LightingZone, PERIMETER_ID):
        db.session.add(LightingZone(
            id=PERIMETER_ID, name="Perimeter & Halo",
            description="Addressable RGB strip around the enclosure edge; "
                        "drives perimeter effects and indirect wall glow.",
            enabled=True, layout="perimeter", led_count=60,
            color_mode="rgb", addressable=True, max_brightness=100,
            default_brightness=60, default_color="#EAB85E",
            start_position="top-left", direction="cw", order_index=0))
    if not db.session.get(LightingZone, MAGIC_ID):
        db.session.add(LightingZone(
            id=MAGIC_ID, name="Mirror Magic",
            description="Miniature LEDs behind the glass — magical stars "
                        "and energy particles over the mirror surface.",
            enabled=True, layout="scatter", led_count=30,
            color_mode="rgb", addressable=True, max_brightness=100,
            default_brightness=50, default_color="#FFF0C7",
            order_index=1))
    db.session.flush()

    for sid, name, lo, hi in PERIMETER_SEGMENTS:
        if not db.session.get(LightingSegment, sid):
            db.session.add(LightingSegment(
                id=sid, zone_id=PERIMETER_ID, name=name,
                start=lo, end=hi, direction="forward"))
    if not LightingSegment.query.filter_by(name="Vertical Sides").first():
        db.session.add(LightingSegment(
            id="seg-vside", zone_id=PERIMETER_ID, name="Vertical Sides",
            members='["seg-right", "seg-left"]'))
    db.session.flush()

    # Character lighting profiles (existing character records only — the
    # palette data is here so a future 'santa' record picks it up).
    for cid, pal in PALETTES.items():
        if not db.session.get(Character, cid):
            continue
        if not db.session.get(CharacterLightingProfile, cid):
            db.session.add(CharacterLightingProfile(
                character_id=cid, primary_color=pal["primary"],
                secondary_color=pal["secondary"],
                accent_colors=str(pal["accents"]).replace("'", '"'),
                palette=str(pal["palette"]).replace("'", '"'),
                default_brightness=60, departure_behavior="fade_out"))
    db.session.flush()

    _seed_scenes()
    db.session.commit()


def _seed_scenes():
    gold, warm = "#EAB85E", "#FFF0C7"
    red, green = "#B82D36", "#2E754A"
    purple, violet = "#8B5CF6", "#CF83FF"
    cyan, ice = "#00D4FF", "#A4F6FF"

    scenes = [
        ("SANTA-LIGHT-001 — Magical Awakening", "santa", [
            _comp("fade_in", PERIMETER_ID, {"color": gold, "brightness": 70,
                                            "duration_ms": 2000}),
            _comp("chase", PERIMETER_ID, {"color": gold, "speed": 1.4,
                                          "trail_length": 8}, 2000, 3000),
            _comp("breathing", PERIMETER_ID, {"color": gold, "brightness": 45,
                                              "period_ms": 4000}, 5000,
                  repeat=True),
            _comp("twinkle", MAGIC_ID, {"color": warm, "brightness": 55,
                                        "density": 25, "seed": 7},
                  1500, repeat=True),
            _comp("sparkle_burst", MAGIC_ID, {"color": warm, "brightness": 90,
                                              "duration_ms": 1200}, 6500),
        ]),
        ("SANTA-LIGHT-002 — Attentive Idle", "santa", [
            _comp("breathing", PERIMETER_ID, {"color": gold, "brightness": 25,
                                              "period_ms": 5000},
                  repeat=True),
            _comp("twinkle", MAGIC_ID, {"color": warm, "brightness": 40,
                                        "density": 15, "seed": 3},
                  repeat=True),
        ]),
        ("SANTA-LIGHT-003 — Thinking", "santa", [
            _comp("chase", PERIMETER_ID, {"color": gold, "brightness": 40,
                                          "speed": 0.6, "trail_length": 10},
                  repeat=True),
            _comp("twinkle", MAGIC_ID, {"color": warm, "brightness": 45,
                                        "density": 35, "seed": 5},
                  repeat=True),
        ]),
        ("SANTA-LIGHT-004 — Jolly Reaction", "santa", [
            _comp("alternating", PERIMETER_ID, {"color": red, "color2": green,
                                                "brightness": 85,
                                                "speed": 2.0}, dur=3000),
            _comp("sparkle_burst", MAGIC_ID, {"color": warm, "brightness": 95,
                                              "duration_ms": 1500}),
        ]),
        ("SANTA-LIGHT-005 — Magical Departure", "santa", [
            _comp("comet", PERIMETER_ID, {"color": gold, "brightness": 50,
                                          "speed": 0.8, "trail_length": 6},
                  dur=3000),
            _comp("fade_out", PERIMETER_ID, {"duration_ms": 3000}, 3000),
            _comp("twinkle", MAGIC_ID, {"color": warm, "brightness": 30,
                                        "density": 15, "seed": 9}, 0, 3500),
            _comp("fade_out", MAGIC_ID, {"duration_ms": 3000}, 3000),
        ]),
        ("PERSOPHANY-LIGHT-001 — Arcane Awakening", "persophany", [
            _comp("converge", "seg-vside", {"color": purple, "brightness": 75,
                                            "speed": 1.2},
                  dur=3500, kind="segment"),
            _comp("solid", PERIMETER_ID, {"color": purple, "brightness": 40},
                  3500, repeat=True),
            _comp("shimmer", MAGIC_ID, {"color": violet, "brightness": 60,
                                        "seed": 4}, 500, repeat=True),
            _comp("energy_release", MAGIC_ID, {"color": violet,
                                               "brightness": 90,
                                               "duration_ms": 1000}, 3000),
        ]),
        ("ORION-LIGHT-001 — System Initialization", "orion", [
            _comp("sequential", PERIMETER_ID, {"color": cyan, "brightness": 80,
                                               "speed": 1.5}, dur=2500),
            _comp("vertical_scan", PERIMETER_ID, {"color": ice,
                                                  "brightness": 70,
                                                  "speed": 1.0},
                  2500, 2500),
            _comp("breathing", PERIMETER_ID, {"color": cyan, "brightness": 35,
                                              "period_ms": 3000}, 5000,
                  repeat=True),
            _comp("pulse", MAGIC_ID, {"color": cyan, "color2": ice,
                                      "brightness": 45, "period_ms": 2000},
                  2500, repeat=True),
        ]),
    ]

    for name, cid, comps in scenes:
        if LightingScene.query.filter_by(name=name).first():
            continue
        sc = LightingScene(name=name, character_id=cid,
                           description="Seeded example — editable",
                           completion="hold",
                           repeat=any(c.get("repeat") for c in comps))
        sc.components_list = comps
        db.session.add(sc)

    # A few library presets so the Preset Library is populated out of the box.
    presets = [
        ("Golden Breathing", "breathing", PERIMETER_ID, "santa",
         {"color": gold, "brightness": 30, "period_ms": 4000}),
        ("Warm White Twinkle", "twinkle", MAGIC_ID, "santa",
         {"color": warm, "brightness": 50, "density": 30, "seed": 11}),
        ("Festive Chase", "chase", PERIMETER_ID, "santa",
         {"color": gold, "color2": red, "brightness": 80, "speed": 1.5,
          "trail_length": 8}),
        ("Golden Sparkle Burst", "sparkle_burst", MAGIC_ID, "santa",
         {"color": gold, "brightness": 95, "duration_ms": 1200}),
        ("Arcane Convergence", "converge", "seg-vside", "persophany",
         {"color": purple, "brightness": 75, "speed": 1.0}),
        ("Magical Shimmer", "shimmer", MAGIC_ID, "persophany",
         {"color": violet, "brightness": 60, "speed": 1.0}),
        ("Cyan System Scan", "vertical_scan", PERIMETER_ID, "orion",
         {"color": cyan, "brightness": 70, "speed": 1.0, "direction": "down"}),
        ("Digital Comet", "comet", PERIMETER_ID, "orion",
         {"color": ice, "brightness": 80, "speed": 1.2, "trail_length": 10}),
        ("Cyan Breathing", "breathing", PERIMETER_ID, "orion",
         {"color": cyan, "brightness": 35, "period_ms": 3000}),
    ]
    for name, eff, target, cid, params in presets:
        if LightingPreset.query.filter_by(name=name).first():
            continue
        kind = "segment" if target.startswith("seg-") else "zone"
        pr = LightingPreset(name=name, effect_type=eff, target_kind=kind,
                            target_id=target, character_id=cid,
                            description="Seeded preset — editable")
        pr.params_dict = params
        db.session.add(pr)
