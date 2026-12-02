"""Lighting Lab Phase 1 — zones, segments, presets, scenes, profiles,
simulated controller ops, safety guardrails and persistence."""
import uuid

from studio.extensions import db as studio_db
from studio.models import LightingSegment, LightingZone
from studio.services.lighting_controller import (LightingError,
                                                 get_lighting_controller)


def _seeded(client):
    """App boot seeds zones/segments/scenes — assert via zones list."""
    d = client.get("/lighting/api/zones").get_json()["data"]
    by = {z["id"]: z for z in d["zones"]}
    return by["zone-perimeter"], by["zone-magic"]


# -- seed + contract --------------------------------------------------------

def test_seed_zones_and_segments(client):
    per, magic = _seeded(client)
    assert per["led_count"] == 60 and per["addressable"] is True
    assert magic["layout"] == "scatter"
    names = {s["name"] for s in per["segments"]}
    assert {"Top", "Right", "Bottom", "Left", "Entire Perimeter",
            "Vertical Sides"} <= names


def test_effect_contract_complete():
    from shared import constants as C
    for required in ("off", "solid", "fade_in", "fade_out", "breathing",
                     "pulse", "twinkle", "sparkle", "sparkle_burst",
                     "shimmer", "chase", "comet", "sequential", "converge",
                     "diverge", "vertical_scan", "rotate", "gradient",
                     "alternating", "palette_cycle", "multicolor_sparkle"):
        assert required in C.LIGHTING_EFFECTS
        for p in C.LIGHTING_EFFECTS[required]["params"]:
            assert "default" in p and "type" in p


# -- zones + segments ---------------------------------------------------------

def test_zone_update_validation(client):
    per, _ = _seeded(client)
    r = client.put(f"/lighting/api/zones/{per['id']}", json={"led_count": 80})
    assert r.get_json()["data"]["zone"]["led_count"] == 80
    # shrinking below an existing segment's range is rejected, not truncated
    r = client.put(f"/lighting/api/zones/{per['id']}",
                   json={"led_count": 10})
    assert r.status_code == 409
    client.put(f"/lighting/api/zones/{per['id']}", json={"led_count": 60})


def test_segment_bounds(client):
    per, _ = _seeded(client)
    r = client.post("/lighting/api/segments",
                    json={"zone_id": per["id"], "name": "Bad",
                          "start": 0, "end": 999})
    assert r.status_code == 400
    r = client.post("/lighting/api/segments",
                    json={"zone_id": per["id"], "name": "Crown",
                          "start": 2, "end": 12})
    assert r.status_code == 201


def test_group_segment_resolves(studio_app):
    with studio_app.app_context():
        vs = LightingSegment.query.filter_by(name="Vertical Sides").first()
        sibs = LightingSegment.query.filter_by(zone_id=vs.zone_id).all()
        px = vs.pixel_indexes(siblings=sibs)
        assert sorted(px) == list(range(15, 30)) + list(range(45, 60))


# -- presets + scenes -----------------------------------------------------------

def test_preset_crud_and_duplicate(client):
    per, magic = _seeded(client)
    r = client.post("/lighting/api/presets", json={
        "name": "T1", "effect_type": "solid", "target_kind": "zone",
        "target_id": magic["id"], "params": {"color": "#FF0000"}})
    assert r.status_code == 201
    pid = r.get_json()["data"]["preset"]["id"]
    r = client.put(f"/lighting/api/presets/{pid}",
                   json={"name": "T1 renamed"})
    assert r.get_json()["data"]["preset"]["name"] == "T1 renamed"
    r = client.post(f"/lighting/api/presets/{pid}/duplicate")
    assert r.status_code == 201
    r = client.delete(f"/lighting/api/presets/{pid}")
    assert r.status_code == 200


def test_preset_rejects_unknown_and_nonaddressable(client):
    _, magic = _seeded(client)
    r = client.post("/lighting/api/presets", json={
        "name": "Bad", "effect_type": "nonsense",
        "target_id": magic["id"]})
    assert r.status_code == 400
    # make the magic zone group-controlled -> needs_pixels effects refuse
    with client.application.app_context():
        z = studio_db.session.get(LightingZone, magic["id"])
        z.addressable = False
        studio_db.session.commit()
    r = client.post("/lighting/api/presets", json={
        "name": "Bad2", "effect_type": "chase",
        "target_kind": "zone", "target_id": magic["id"]})
    assert r.status_code == 400


def test_scene_seed_and_validation(client):
    scenes = client.get("/lighting/api/scenes").get_json()["data"]["scenes"]
    assert len(scenes) >= 7
    names = {s["name"] for s in scenes}
    assert any("PERSOPHANY" in n for n in names)
    assert any("ORION" in n for n in names)


def test_scene_play_and_timeline(client):
    scenes = client.get("/lighting/api/scenes").get_json()["data"]["scenes"]
    sc = [s for s in scenes if "PERSOPHANY" in s["name"]][0]
    r = client.post(f"/lighting/api/scenes/{sc['id']}/preview")
    d = r.get_json()["data"]
    assert r.status_code == 200 and len(d["activated"]) == 4


def test_profiles_seeded(client):
    profs = client.get("/lighting/api/profiles").get_json()["data"]["profiles"]
    assert "persophany" in profs and "orion" in profs
    assert profs["persophany"]["primary_color"] == "#8B5CF6"
    assert "#00D4FF" in profs["orion"]["palette"]


# -- controller + safety ----------------------------------------------------------

def test_controller_blackout_latch(studio_app):
    with studio_app.app_context():
        ctrl = get_lighting_controller()
        ctrl.configure_zones([{"id": "z1", "enabled": True,
                               "addressable": True, "max_brightness": 100}])
        ctrl.play_preset({"effect_type": "solid", "target_kind": "zone",
                          "target_id": "z1", "params": {}, "id": "p1"})
        assert len(ctrl.active) == 1
        ctrl.blackout_all()
        assert ctrl.blackout is True and ctrl.active == []
        # no silent restore — state stays dark until explicit play/resume
        st = ctrl.active_state()["data"]
        assert st["effects"] == [] and st["blackout"] is True
        ctrl.resume()
        assert ctrl.blackout is False and ctrl.active == []


def test_brightness_caps(studio_app):
    with studio_app.app_context():
        ctrl = get_lighting_controller()
        ctrl.configure_zones([{"id": "z1", "enabled": True,
                               "addressable": True, "max_brightness": 40}])
        entry = ctrl._activate("solid", "zone", "z1",
                               {"color": "#FFF", "brightness": 100})
        assert entry["params"]["brightness"] == 40
        r = ctrl.set_brightness("z1", 90)
        assert r["data"]["brightness"] == 40


def test_flash_guard(studio_app):
    with studio_app.app_context():
        ctrl = get_lighting_controller()
        ctrl.configure_zones([{"id": "z1", "enabled": True,
                               "addressable": True, "max_brightness": 100}])
        entry = ctrl._activate("breathing", "zone", "z1",
                               {"period_ms": 5})
        assert entry["params"]["period_ms"] >= 100


def test_unknown_effect_rejected(studio_app):
    with studio_app.app_context():
        ctrl = get_lighting_controller()
        ctrl.configure_zones([{"id": "z1", "enabled": True,
                               "addressable": True, "max_brightness": 100}])
        try:
            ctrl._activate("teleport", "zone", "z1", {})
            assert False
        except LightingError:
            pass


def test_play_blackout_api(client):
    r = client.post("/lighting/api/play", json={
        "effect_type": "breathing", "target_kind": "zone",
        "target_id": "zone-perimeter",
        "params": {"color": "#00D4FF"}})
    assert r.status_code == 200
    r = client.post("/lighting/api/blackout")
    assert r.get_json()["data"]["blackout"] is True
    st = client.get("/lighting/api/state").get_json()["data"]
    assert st["effects"] == [] and st["blackout"] is True


def test_export_roundtrip(client):
    d = client.get("/lighting/api/export").get_json()["data"]
    assert d["format"] == "magicmirror-lighting"
    assert d["zones"] and d["scenes"]
    # import of the same payload is idempotent (name-collision skip)
    r = client.post("/lighting/api/import", json=d)
    assert r.get_json()["data"]["imported"]["zones"] == 0
