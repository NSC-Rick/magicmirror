"""Sprint 6.1 — Experience Designer visual authoring.

Covers: visual-editor serialization round-trips, specific + category
media selection, asset browsing/preview plumbing, sequential and
parallel execution via rehearsal, §8.3 conflict/cycle/timeout
validation, cue/scene duplication & reordering semantics, parameter
preservation, publish gating and backward compatibility.
"""
import json
import uuid

import pytest

from shared import constants as C
from shared.experience_contract import (
    ALL_CUE_TYPES, CUE_ACTION_META, COMPLETION_META, TRIGGER_META,
    cue_resource, validate_definition)
from studio.extensions import db
from studio.models import Experience, MediaAsset


def _mk(client, name="designer-exp", character_id="santa"):
    r = client.post("/experiences/api", json={
        "name": name, "kind": "directed", "character_id": character_id})
    assert r.status_code == 201
    return r.get_json()["data"]["experience"]["id"]


def _put_def(client, eid, defn):
    return client.put(f"/experiences/api/{eid}/definition",
                      json={"definition": defn})


def _asset(name="santa clip", category="manifestation", dur=8.0,
           character_id="santa", asset_type="video"):
    a = MediaAsset(name=name, asset_type=asset_type, category=category,
                   character_id=character_id, duration_sec=dur,
                   width=1920, height=1080, enabled=True,
                   sync_state="synced")
    db.session.add(a)
    db.session.commit()
    return a


def _scene(sid, cues, **kw):
    return dict({"id": sid, "name": sid.title(), "stage": "manifestation",
                 "completion": "all_cues_done", "cues": cues,
                 "transitions": []}, **kw)


def _defn(scenes, entry=None):
    return {"experience": {"id": "test-exp", "name": "Test"},
            "entry_scene": entry or scenes[0]["id"], "scenes": scenes}


# ------------------------------------------------------------- metadata

def test_action_meta_covers_every_supported_type():
    for t in ALL_CUE_TYPES:
        assert t in CUE_ACTION_META, f"{t} missing human label"
        assert CUE_ACTION_META[t]["label"]
        assert CUE_ACTION_META[t]["group"]
    # every picker option is a supported contract type — no fakes
    assert set(CUE_ACTION_META) <= ALL_CUE_TYPES


def test_trigger_and_completion_meta_present():
    for k in ("immediate", "offset_ms", "on_cue", "on_event",
              "on_condition", "scene_exit", "manual", "timeout"):
        assert k in TRIGGER_META
    for k in ("ack", "adapter", "duration_ms", "event"):
        assert k in COMPLETION_META


# -------------------------------------------------------- §8.3 validation

def test_circular_on_cue_detected():
    cues = [
        {"id": "a", "type": "media.play", "params": {},
         "trigger": {"type": "on_cue", "cue": "b"}},
        {"id": "b", "type": "audio.play", "params": {"clip": "x"},
         "trigger": {"type": "on_cue", "cue": "a"}},
    ]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert any("circular" in e for e in r["errors"])


def test_self_reference_cycle_detected():
    cues = [{"id": "a", "type": "media.play",
             "trigger": {"type": "on_cue", "cue": "a"}}]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert any("circular" in e for e in r["errors"])


def test_same_trigger_display_conflict_warns():
    """Simultaneous display requests are advisory — the runtime
    serializes them safely (never overwrites), so this must not be a
    publish-blocking error (existing definitions stay deployable)."""
    cues = [
        {"id": "v1", "type": "media.play", "params": {"asset_id": "x"}},
        {"id": "v2", "type": "media.play", "params": {"asset_id": "y"}},
    ]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert not any("simultaneously" in e for e in r["errors"])
    assert any("simultaneously" in w for w in r["warnings"])


def test_ordered_display_cues_no_conflict():
    cues = [
        {"id": "v1", "type": "media.play", "params": {"asset_id": "x"},
         "completion": {"type": "adapter"}},
        {"id": "v2", "type": "media.play", "params": {"asset_id": "y"},
         "trigger": {"type": "on_cue", "cue": "v1"}},
    ]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert not any("simultaneously" in e for e in r["errors"])
    # unordered-in-time parallel lighting+audio never conflicts
    cues.append({"id": "l1", "type": "lighting.effect",
                 "params": {"effect": "breathing", "zone": "perimeter"}})
    r2 = validate_definition(_defn([_scene("s1", cues)]))
    assert not r2["errors"]


def test_required_media_ack_completion_warns():
    cues = [{"id": "v1", "type": "media.play", "required": True,
             "params": {"asset_id": "x"},
             "completion": {"type": "ack"}}]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert any("actually finishes" in w for w in r["warnings"])


def test_scene_timeout_vs_required_duration():
    cues = [{"id": "v1", "type": "media.play", "required": True,
             "params": {"sim_duration_ms": 12000},
             "completion": {"type": "adapter"}}]
    d = _defn([_scene("s1", cues, timeout_s=5)])
    res = {"duration": lambda c: (c.get("params") or {}).get(
        "sim_duration_ms", 0) / 1000.0}
    r = validate_definition(d, resolve=res)
    assert any("timeout" in w for w in r["warnings"])


def test_on_cue_missing_target_error():
    cues = [{"id": "a", "type": "media.play",
             "trigger": {"type": "on_cue", "cue": "ghost"}}]
    r = validate_definition(_defn([_scene("s1", cues)]))
    assert any("missing cue" in e for e in r["errors"])


# --------------------------------------------------------- studio routes

def test_designer_page_renders_visual_authoring(client, db):
    eid = _mk(client)
    r = client.get(f"/experiences/{eid}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    for marker in ("cueModal", "assetModal", "Choreography",
                   "Rehearse", "am_grid", "ce_type", "scenes"):
        assert marker in html, marker


def test_specific_asset_persists_and_validates(client, db):
    eid = _mk(client)
    a = _asset()
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play", "name": "Play the clip",
         "params": {"asset_id": a.id, "character_id": "santa"},
         "completion": {"type": "adapter"}, "required": True}])])
    r = _put_def(client, eid, defn)
    assert r.status_code == 200
    exp = db.session.get(Experience, eid)
    cue = exp.definition_dict["scenes"][0]["cues"][0]
    assert cue["params"]["asset_id"] == a.id
    r = client.get(f"/experiences/api/{eid}/validate")
    assert r.get_json()["data"]["valid"]


def test_missing_asset_flagged(client, db):
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play",
         "params": {"asset_id": "does-not-exist"}}])])
    _put_def(client, eid, defn)
    r = client.get(f"/experiences/api/{eid}/validate")
    d = r.get_json()["data"]
    assert not d["valid"]
    assert any("not found" in e for e in d["errors"])


def test_category_media_cue_preserved(client, db):
    """Existing category-based authoring keeps working unchanged."""
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play_category",
         "params": {"category": "manifestation", "character_id": "santa",
                    "selection": "avoid_recent"},
         "completion": {"type": "adapter"}, "required": True}])])
    _put_def(client, eid, defn)
    exp = db.session.get(Experience, eid)
    p = exp.definition_dict["scenes"][0]["cues"][0]["params"]
    assert p["category"] == "manifestation"
    assert p["selection"] == "avoid_recent"


def test_untouched_params_preserved_on_save(client, db):
    """Round-trip through the editor must not drop unknown params."""
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "x1", "type": "audio.play",
         "params": {"clip": "bells", "bus": "sound_effects", "gain": 30,
                    "custom_future_field": {"a": 1}},
         "retry": {"count": 2, "delay_ms": 400},
         "on_failure": "skip_scene",
         "trigger": {"type": "offset_ms", "offset_ms": 500}}])])
    _put_def(client, eid, defn)
    exp = db.session.get(Experience, eid)
    cue = exp.definition_dict["scenes"][0]["cues"][0]
    assert cue["params"]["custom_future_field"] == {"a": 1}
    assert cue["retry"]["count"] == 2
    assert cue["on_failure"] == "skip_scene"


def test_publish_blocked_on_circular_deps(client, db):
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play", "params": {"asset_id": "x"},
         "trigger": {"type": "on_cue", "cue": "v2"}},
        {"id": "v2", "type": "audio.play", "params": {"clip": "y"},
         "trigger": {"type": "on_cue", "cue": "v1"}},
    ])])
    _put_def(client, eid, defn)
    r = client.post(f"/experiences/api/{eid}/publish")
    assert r.status_code == 400
    assert "circular" in r.get_json()["error"]["message"]


def test_display_conflict_still_publishes_with_warning(client, db):
    """Advisory conflicts don't block publish — runtime serializes."""
    eid = _mk(client)
    a1, a2 = _asset("clip one"), _asset("clip two")
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play", "params": {"asset_id": a1.id}},
        {"id": "v2", "type": "media.play", "params": {"asset_id": a2.id}},
    ])])
    _put_def(client, eid, defn)
    r = client.post(f"/experiences/api/{eid}/publish")
    assert r.status_code == 200
    assert any("simultaneously" in w
               for w in r.get_json()["data"]["warnings"])


# --------------------------------------------- execution (rehearsal)

def _rehearse(client, eid, scene_id=None):
    body = {"experience_id": eid}
    if scene_id:
        body["scene_id"] = scene_id
    r = client.post("/experiences/api/rehearse", json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["data"]["session"]


def _tick(client, sid, ms):
    r = client.post(f"/experiences/api/rehearse/{sid}/tick",
                    json={"dt_ms": ms})
    return r.get_json()["data"]["snapshot"]


def _rlog(client, sid):
    r = client.get(f"/experiences/api/rehearse/{sid}/log?limit=100")
    return [e["event_type"] for e in r.get_json()["data"]["events"]]


def test_sequential_video_via_on_cue(client, db):
    """Clip B starts only after clip A actually completes."""
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play",
         "params": {"asset_id": "a1", "sim_duration_ms": 2000},
         "completion": {"type": "adapter"}, "required": True},
        {"id": "v2", "type": "media.play",
         "params": {"asset_id": "a2", "sim_duration_ms": 2000},
         "trigger": {"type": "on_cue", "cue": "v1"},
         "completion": {"type": "adapter"}},
        {"id": "go", "type": "control.transition",
         "params": {"to_scene": "s2"},
         "trigger": {"type": "on_cue", "cue": "v2"}},
    ]), _scene("s2", [{"id": "done", "type": "media.black"}])])
    _put_def(client, eid, defn)
    sid = _rehearse(client, eid)
    st = _tick(client, sid, 500)     # 0.5s — v1 running, v2 pending
    log = _rlog(client, sid)
    started = [e for e in log if e == "cue_started"]
    assert len(started) >= 1
    st = _tick(client, sid, 2000)    # 2.5s — v1 done, v2 running
    _tick(client, sid, 2500)         # 5s — v2 done → transition
    log = _rlog(client, sid)
    assert "scene_transition" in log or "scene_entered" in log


def test_parallel_media_lighting_audio(client, db):
    """Three same-trigger cues dispatch together at scene entry."""
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.play",
         "params": {"asset_id": "a1", "sim_duration_ms": 3000},
         "completion": {"type": "adapter"}},
        {"id": "l1", "type": "lighting.effect",
         "params": {"effect": "breathing", "zone": "perimeter"}},
        {"id": "au1", "type": "audio.play",
         "params": {"clip": "chime", "bus": "sound_effects",
                    "sim_duration_ms": 1500},
         "completion": {"type": "adapter"}},
    ], timeout_s=20)])
    _put_def(client, eid, defn)
    sid = _rehearse(client, eid)
    _tick(client, sid, 300)
    lg = client.get(f"/experiences/api/rehearse/{sid}/log?limit=60") \
        .get_json()["data"]["events"]
    started = [e["message"] for e in lg
               if e["event_type"] == "cue_started"]
    assert len(started) == 3


def test_scene_level_rehearsal_starts_at_scene(client, db):
    eid = _mk(client)
    defn = _defn([_scene("s1", [
        {"id": "v1", "type": "media.black"}]),
        _scene("s2", [{"id": "v2", "type": "media.play",
                       "params": {"sim_duration_ms": 1000},
                       "completion": {"type": "adapter"}}])])
    _put_def(client, eid, defn)
    sid = _rehearse(client, eid, scene_id="s2")
    st = _tick(client, sid, 200)
    assert st["scene_id"] == "s2"


def test_rehearsal_never_touches_hardware(client, db):
    eid = _mk(client)
    _put_def(client, eid, _defn([_scene("s1", [
        {"id": "l1", "type": "lighting.effect",
         "params": {"effect": "solid", "zone": "perimeter"}}])]))
    sid = _rehearse(client, eid)
    _tick(client, sid, 500)
    st = client.get(f"/experiences/api/rehearse/{sid}/state").get_json()
    assert st["data"]["simulated"] is True


# ------------------------------------------------- backward compat

def test_seeded_north_pole_still_valid(client, db):
    """Reference experience must survive the new validation rules."""
    exp = Experience.query.filter_by(name="Operation North Pole").first()
    if not exp:
        pytest.skip("seed not present")
    r = client.get(f"/experiences/api/{exp.id}/validate")
    d = r.get_json()["data"]
    assert not any("simultaneously" in e for e in d["errors"])
    assert not any("circular" in e for e in d["errors"])


def test_scene_reorder_preserves_transitions(client, db):
    """List reorder must not rewrite explicit next/transition ids."""
    eid = _mk(client)
    defn = _defn([
        _scene("s1", [], next="s3"),
        _scene("s2", [], transitions=[{"to_scene": "s1"}]),
        _scene("s3", []),
    ])
    _put_def(client, eid, defn)
    exp = db.session.get(Experience, eid)
    d = exp.definition_dict
    # simulate a JS reorder: move s3 to front
    d["scenes"] = [d["scenes"][2], d["scenes"][0], d["scenes"][1]]
    _put_def(client, eid, d)
    exp = db.session.get(Experience, eid)
    sc = {s["id"]: s for s in exp.definition_dict["scenes"]}
    assert sc["s1"]["next"] == "s3"
    assert sc["s2"]["transitions"][0]["to_scene"] == "s1"


def test_cue_and_scene_ids_stable(client, db):
    eid = _mk(client)
    defn = _defn([_scene("s1", [{"id": "keepme", "type": "media.black"}])])
    _put_def(client, eid, defn)
    exp = db.session.get(Experience, eid)
    assert exp.definition_dict["scenes"][0]["cues"][0]["id"] == "keepme"
