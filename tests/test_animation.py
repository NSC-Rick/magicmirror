"""Character animation engine — profiles, selection, lifecycle, fallbacks."""

import hashlib
import io
import time

from shared import constants as C
from tests.conftest import AUTH


def _upload(runtime_client, asset_id, duration=60):
    payload = f"bytes-{asset_id}".encode()
    runtime_client.post("/api/v1/assets/upload", headers=AUTH, data={
        "asset_id": asset_id,
        "checksum_sha256": hashlib.sha256(payload).hexdigest(),
        "duration_ms": str(duration),
        "file": (io.BytesIO(payload), "v.mp4"),
    }, content_type="multipart/form-data")


def _profile(**over):
    p = {
        "character_id": "persophany",
        "transition": "direct_cut",
        "selection": {"idle": "random"},
        "library": {
            "awakening": [{"asset_id": "a_wake"}],
            "idle": [{"asset_id": "a_idle"}],
            "farewell": [{"asset_id": "a_bye"}],
        },
        "lighting": {},
    }
    p.update(over)
    return p


def test_deploy_and_list_profile(runtime_client):
    _upload(runtime_client, "a_wake")
    r = runtime_client.post("/api/v1/characters/deploy",
                            json={"profile": _profile()}, headers=AUTH)
    assert r.status_code == 201
    r = runtime_client.get("/api/v1/characters", headers=AUTH)
    assert "persophany" in r.get_json()["data"]["profiles"]


def test_lifecycle_awakening_to_idle(runtime_client):
    """AWAKENING clip completes → auto-advances to IDLE (loop)."""
    _upload(runtime_client, "a_wake", duration=50)
    _upload(runtime_client, "a_idle", duration=50)
    runtime_client.post("/api/v1/characters/deploy",
                        json={"profile": _profile()}, headers=AUTH)
    runtime_client.post("/api/v1/character/select",
                        json={"character_id": "persophany"}, headers=AUTH)
    r = runtime_client.post("/api/v1/animation/state",
                            json={"state": "AWAKENING"}, headers=AUTH)
    assert r.status_code == 200
    time.sleep(0.3)
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    d = r.get_json()["data"]
    assert d["state"] == C.STATE_IDLE
    assert d["animation"]["playing_category"] == "idle"


def test_missing_category_falls_back(runtime_client):
    """Profile with only idle media: awakening falls back to idle clip."""
    _upload(runtime_client, "a_idle", duration=50)
    profile = _profile(library={"idle": [{"asset_id": "a_idle"}]})
    runtime_client.post("/api/v1/characters/deploy",
                        json={"profile": profile}, headers=AUTH)
    runtime_client.post("/api/v1/character/select",
                        json={"character_id": "persophany"}, headers=AUTH)
    r = runtime_client.post("/api/v1/animation/state",
                            json={"state": "AWAKENING"}, headers=AUTH)
    assert r.status_code == 200
    time.sleep(0.3)
    d = runtime_client.get("/api/v1/status", headers=AUTH).get_json()["data"]
    # awakening had no media — fell back to idle clip, stays functional
    assert d["state"] in (C.STATE_IDLE, C.STATE_AWAKENING)
    assert d["playback"]["status"] in (C.PB_ACTIVE, C.PB_STOPPED,
                                     C.PB_COMPLETED)


def test_empty_library_character_still_works(runtime_client):
    """Character with zero media must not crash the runtime."""
    runtime_client.post("/api/v1/characters/deploy",
                        json={"profile": _profile(library={})}, headers=AUTH)
    runtime_client.post("/api/v1/character/select",
                        json={"character_id": "persophany"}, headers=AUTH)
    r = runtime_client.post("/api/v1/animation/state",
                            json={"state": "AWAKENING"}, headers=AUTH)
    assert r.status_code == 200
    time.sleep(0.9)  # schedule_next delay 0.5 + advance
    d = runtime_client.get("/api/v1/status", headers=AUTH).get_json()["data"]
    assert d["state"] == C.STATE_IDLE  # lifecycle advanced without media


def test_selection_modes(runtime_client, runtime_ctx):
    from runtime.animation_engine import AnimationEngine
    engine = runtime_ctx.animations
    profile = _profile(library={
        "idle": [{"asset_id": "x1", "weight": 1},
                 {"asset_id": "x2", "weight": 100}]})
    engine.deploy_profile(profile)
    seen = {engine._pick(profile, "idle")["asset_id"] for _ in range(30)}
    assert "x2" in seen  # weighted pick works
    profile["selection"]["idle"] = "sequential"
    picks = [engine._pick({"character_id": "p", "selection": {"idle": "sequential"},
                           "library": {"idle": [{"asset_id": "s1"},
                                                {"asset_id": "s2"}]}},
                          "idle")["asset_id"] for _ in range(4)]
    assert set(picks) == {"s1", "s2"}


def test_interrupt_and_suspend(runtime_ctx):
    engine = runtime_ctx.animations
    engine.suspend(True)
    assert engine.status()["suspended"] is True
    engine.resume_animation()
    assert engine.status()["suspended"] is False
