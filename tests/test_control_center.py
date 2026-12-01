"""Character Control Center tests — MM-020..MM-024 (P1).

Covers: canonical category synchronization, presentation defaults for new
categories, character-specific availability/counts, auto/random/manual
selection, manual-mode validation (no silent substitution), simulator and
live-runtime API compatibility, unreachable-runtime behavior, and that the
existing operational controls are preserved.
"""

import io
import uuid

from shared import constants as C
from studio.extensions import db as studio_db
from studio.models import Device, MediaAsset
from studio.services.adapter import get_adapter


# -- helpers ------------------------------------------------------------------

def _sim_device_id(client):
    devices = client.get("/devices/api").get_json()["data"]["devices"]
    return [d for d in devices if d["mode"] == "simulated"][0]["id"]


def _asset(character_id, category, name=None, enabled=True):
    a = MediaAsset(
        id=uuid.uuid4().hex,
        character_id=character_id,
        name=name or f"{category}-{uuid.uuid4().hex[:6]}",
        asset_type="video",
        category=category,
        enabled=enabled,
        storage_path=f"fake/{uuid.uuid4().hex}.mp4",
    )
    studio_db.session.add(a)
    return a


def _seed_assets(studio_app, device_id, char_id="persophany"):
    """Two idle assets (deployed), one greeting (undeployed), one
    belonging to another character. Returns id-holder namespaces —
    ORM objects detach once the app context closes."""
    with studio_app.app_context():
        a1 = _asset(char_id, "idle", "Idle Loop A")
        a2 = _asset(char_id, "idle", "Idle Loop B")
        a3 = _asset(char_id, "greeting", "Hello Wave")
        other = _asset("orion", "idle", "ORION Idle")
        studio_db.session.commit()
        # deploy a1 + a2 + other to the simulated runtime
        dev = studio_db.session.get(Device, device_id)
        sim = get_adapter(dev)
        for a in (a1, a2, other):
            sim._assets[a.id] = {
                "asset_id": a.id, "name": a.name, "category": a.category,
                "character_id": a.character_id, "duration_ms": 5000,
            }
        from types import SimpleNamespace as NS
        return (NS(id=a1.id), NS(id=a2.id), NS(id=a3.id), NS(id=other.id))


# ---------------------------------------------------------------------------
# canonical synchronization + presentation
# ---------------------------------------------------------------------------

def test_sections_cover_all_canonical_categories():
    covered = [c["id"] for g in C.control_center_sections()
               for c in g["categories"]]
    assert set(covered) == set(C.MEDIA_CATEGORIES)
    assert len(covered) == len(C.MEDIA_CATEGORIES)  # none duplicated/missing


def test_section_groups_match_spec():
    groups = {g["id"]: [c["id"] for c in g["categories"]]
              for g in C.control_center_sections()}
    assert groups["arrival"] == ["awakening", "emergence", "introduction",
                                 "greeting"]
    assert groups["interaction"] == [
        "idle", "listening", "acknowledgment", "thinking",
        "extended_waiting", "speaking", "reaction", "clarification"]
    assert groups["special"] == ["special_effect", "error_fallback"]
    assert groups["farewell"] == ["farewell", "departure"]


def test_new_category_gets_default_presentation():
    """A category added to MEDIA_CATEGORIES without a presentation entry
    automatically appears — under 'other' with a derived label."""
    meta = C.category_presentation("calibration_spin")
    assert meta["group"] == "other"
    assert meta["label"] == "Calibration Spin"
    assert meta["id"] == "calibration_spin"
    # and it shows up in sections when the canonical list grows
    C.MEDIA_CATEGORIES.append("calibration_spin")
    try:
        cats = [c["id"] for g in C.control_center_sections()
                for c in g["categories"]]
        assert "calibration_spin" in cats
    finally:
        C.MEDIA_CATEGORIES.remove("calibration_spin")


def test_presentation_has_display_fields():
    for cat in C.MEDIA_CATEGORIES:
        p = C.category_presentation(cat)
        assert p["label"] and p["icon"] and p["group"]


# ---------------------------------------------------------------------------
# availability endpoint
# ---------------------------------------------------------------------------

def test_categories_endpoint_all_canonical(client):
    did = _sim_device_id(client)
    d = client.get(f"/api/control/categories?device_id={did}").get_json()["data"]
    ids = [c["id"] for c in d["categories"]]
    assert ids == C.MEDIA_CATEGORIES
    group_ids = [g["id"] for g in d["groups"]]
    assert group_ids == ["arrival", "interaction", "special", "farewell"]
    for c in d["categories"]:
        assert c["label"] and c["icon"] and c["group"]


def test_categories_counts_and_states(studio_app, client):
    did = _sim_device_id(client)
    a1, a2, a3, other = _seed_assets(studio_app, did)
    d = client.get(
        f"/api/control/categories?device_id={did}"
        "&character_id=persophany").get_json()["data"]
    by = {c["id"]: c for c in d["categories"]}
    assert by["idle"]["associated"] == 2
    assert by["idle"]["deployed"] == 2
    assert by["idle"]["state"] == "ready"
    assert by["greeting"]["associated"] == 1
    assert by["greeting"]["deployed"] == 0
    assert by["greeting"]["state"] == "undeployed"
    assert by["speaking"]["associated"] == 0
    assert by["speaking"]["state"] == "empty"
    # orion's idle asset is NOT counted for persophany (no substitution)
    assert by["idle"]["associated"] == 2
    assert d["totals"]["associated"] == 3
    assert d["totals"]["deployed"] == 2
    assert d["runtime"]["reachable"] is True


def test_categories_character_switch_changes_availability(studio_app, client):
    did = _sim_device_id(client)
    _seed_assets(studio_app, did)
    d = client.get(
        f"/api/control/categories?device_id={did}"
        "&character_id=orion").get_json()["data"]
    by = {c["id"]: c for c in d["categories"]}
    assert by["idle"]["associated"] == 1  # only orion's own
    assert by["idle"]["deployed"] == 1
    assert by["greeting"]["state"] == "empty"


def test_category_assets_list(studio_app, client):
    did = _sim_device_id(client)
    a1, a2, a3, other = _seed_assets(studio_app, did)
    d = client.get(
        f"/api/control/categories/idle/assets?device_id={did}"
        "&character_id=persophany").get_json()["data"]
    ids = {a["id"] for a in d["assets"]}
    assert ids == {a1.id, a2.id}              # orion's asset excluded
    assert all(a["deployed"] for a in d["assets"])
    d2 = client.get(
        f"/api/control/categories/greeting/assets?device_id={did}"
        "&character_id=persophany").get_json()["data"]
    assert d2["assets"][0]["deployed"] is False
    assert client.get("/api/control/categories/bogus/assets"
                      "?device_id=x").status_code == 400


# ---------------------------------------------------------------------------
# triggers — auto / random / manual
# ---------------------------------------------------------------------------

def test_trigger_auto_plays_deployed_asset(studio_app, client):
    did = _sim_device_id(client)
    a1, a2, a3, other = _seed_assets(studio_app, did)
    r = client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "idle", "selection": "auto"})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()["data"]
    assert d["triggered"] is True
    assert d["asset_id"] in (a1.id, a2.id)
    assert d["category"] == "idle"


def test_trigger_random_avoids_immediate_repeat(studio_app, client):
    did = _sim_device_id(client)
    a1, a2, *_ = _seed_assets(studio_app, did)
    picks = set()
    for _ in range(4):
        d = client.post("/api/control/category", json={
            "device_id": did, "character_id": "persophany",
            "category": "idle", "selection": "random"}).get_json()["data"]
        picks.add(d["asset_id"])
    assert picks == {a1.id, a2.id}  # alternated, never immediate repeat


def test_trigger_manual_specific_asset(studio_app, client):
    did = _sim_device_id(client)
    a1, a2, a3, other = _seed_assets(studio_app, did)
    d = client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "idle", "selection": "manual",
        "asset_id": a2.id}).get_json()["data"]
    assert d["asset_id"] == a2.id
    assert d["asset_name"] == "Idle Loop B"


def test_trigger_manual_rejects_wrong_character(studio_app, client):
    """No silent substitution: orion's asset refused for persophany."""
    did = _sim_device_id(client)
    _, _, _, other = _seed_assets(studio_app, did)
    r = client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "idle", "selection": "manual", "asset_id": other.id})
    assert r.status_code == 400


def test_trigger_manual_rejects_wrong_category(studio_app, client):
    did = _sim_device_id(client)
    _, _, a3, _ = _seed_assets(studio_app, did)  # a3 is 'greeting'
    r = client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "idle", "selection": "manual", "asset_id": a3.id})
    assert r.status_code == 400


def test_trigger_unknown_category_rejected(client):
    did = _sim_device_id(client)
    r = client.post("/api/control/category", json={
        "device_id": did, "category": "bogus"})
    assert r.status_code == 400


def test_trigger_empty_category_reports_missing(studio_app, client):
    did = _sim_device_id(client)
    _seed_assets(studio_app, did)
    r = client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "speaking"})
    assert r.status_code == 502  # runtime refused — no deployed assets
    assert "no deployed assets" in r.get_json()["error"]["message"]


def test_trigger_updates_playback_status(studio_app, client):
    did = _sim_device_id(client)
    a1, *_ = _seed_assets(studio_app, did)
    client.post("/api/control/category", json={
        "device_id": did, "character_id": "persophany",
        "category": "idle", "selection": "manual", "asset_id": a1.id,
        "loop": True})
    s = client.get(f"/api/status?device_id={did}").get_json()["data"]["status"]
    pb = s["playback"]
    assert pb["category"] == "idle"
    assert pb["loop"] is True
    assert pb["on_complete"] == "loop"
    assert pb["status"] == "active"


def test_unreachable_runtime_all_unavailable(studio_app, client):
    """Live device that can't be reached: categories still listed, all
    marked unavailable; trigger surfaces a device error (502)."""
    with studio_app.app_context():
        dev = Device(name="Dead Pi", mode="live", host="127.0.0.1", port=1,
                     api_token="t", active_character_id="persophany")
        studio_db.session.add(dev)
        studio_db.session.commit()
        did = dev.id
    d = client.get(
        f"/api/control/categories?device_id={did}").get_json()["data"]
    assert d["runtime"]["reachable"] is False
    assert all(c["state"] == "unavailable" for c in d["categories"])
    r = client.post("/api/control/category", json={
        "device_id": did, "category": "idle"})
    assert r.status_code == 502


# ---------------------------------------------------------------------------
# live runtime API compatibility (real Flask app, null backend)
# ---------------------------------------------------------------------------

def test_runtime_category_endpoint(runtime_client):
    """POST /api/v1/animation/category plays a deployed asset via the
    animation engine's selection — tracker reports the category."""
    store = runtime_client.application.ctx.assets.store
    store(io.BytesIO(b"fake"), "a1", "idle1.mp4",
          meta={"category": "idle", "character_id": "persophany",
                "name": "Idle One"})
    store(io.BytesIO(b"fake"), "a2", "think.mp4",
          meta={"category": "thinking", "character_id": "persophany"})
    r = runtime_client.post("/api/v1/animation/category", json={
        "category": "idle", "character_id": "persophany"},
        headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()["data"]
    assert d["triggered"] is True
    assert d["asset_id"] == "a1"
    assert d["playback"]["category"] == "idle"
    assert d["playback"]["on_complete"] == "black"


def test_runtime_category_manual_asset(runtime_client):
    runtime_client.application.ctx.assets.store(io.BytesIO(b"f"), "t1", "t.mp4",
                             meta={"category": "thinking",
                                   "character_id": "persophany"})
    r = runtime_client.post("/api/v1/animation/category", json={
        "category": "thinking", "asset_id": "t1"},
        headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 200
    assert r.get_json()["data"]["asset_id"] == "t1"


def test_runtime_category_missing_pool(runtime_client):
    r = runtime_client.post("/api/v1/animation/category", json={
        "category": "departure"}, headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 409


def test_runtime_category_random_selection(runtime_client):
    for i in range(3):
        runtime_client.application.ctx.assets.store(
            io.BytesIO(b"f"), f"r{i}", f"r{i}.mp4",
            meta={"category": "idle", "character_id": "persophany"})
    seen = set()
    for _ in range(6):
        d = runtime_client.post("/api/v1/animation/category", json={
            "category": "idle", "character_id": "persophany",
            "selection": "random"},
            headers={"Authorization": "Bearer test-token"}).get_json()["data"]
        seen.add(d["asset_id"])
    assert len(seen) >= 2


def test_runtime_capabilities_report_trigger(runtime_client):
    d = runtime_client.get("/api/v1/capabilities",
                           headers={"Authorization": "Bearer test-token"}
                           ).get_json()["data"]
    assert d["media_categories"] == C.MEDIA_CATEGORIES
    assert d["category_trigger"] is True
    assert "playback_options" in d


# ---------------------------------------------------------------------------
# preservation of existing controls
# ---------------------------------------------------------------------------

def test_existing_controls_intact(client):
    did = _sim_device_id(client)
    for action, body in [("presence", {}), ("stop", {}), ("black", {}),
                         ("volume", {"volume": 40}), ("restart", {})]:
        r = client.post(f"/api/control/{action}",
                        json={**body, "device_id": did})
        assert r.status_code == 200, f"{action}: {r.get_json()}"
    r = client.post("/api/control/awaken", json={"device_id": did})
    assert r.status_code == 200


def test_dashboard_renders_control_center(client):
    html = client.get("/").get_data(as_text=True)
    assert "Character Control Center" in html
    assert "Runtime Operations" in html
    for btn in ("Awaken", "Simulate Presence", "Stop Playback",
                "Return to Black", "Restart Runtime", "Maintenance", "Resume"):
        assert btn in html
    for mode in ("Auto", "Random", "Manual"):
        assert mode in html
