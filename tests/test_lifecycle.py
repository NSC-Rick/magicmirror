"""Playback lifecycle — status transitions, position, completion, errors.

Uses the null backend (synthetic but real lifecycle plumbing) + the runtime
API for end-to-end coverage.
"""

import time

from shared import constants as C
from tests.conftest import AUTH


def _upload(runtime_client, tmp_asset_payload=b"vid-bytes"):
    import io, hashlib
    return runtime_client.post("/api/v1/assets/upload", headers=AUTH, data={
        "asset_id": "lc1",
        "checksum_sha256": hashlib.sha256(tmp_asset_payload).hexdigest(),
        "duration_ms": "150",
        "file": (io.BytesIO(tmp_asset_payload), "v.mp4"),
    }, content_type="multipart/form-data")


def test_lifecycle_completes(runtime_client):
    _upload(runtime_client)
    r = runtime_client.post("/api/v1/playback/play",
                            json={"asset_id": "lc1"}, headers=AUTH)
    assert r.status_code == 200
    pb = r.get_json()["data"]["playback"]
    assert pb["status"] in (C.PB_STARTING, C.PB_ACTIVE)
    assert pb["asset_id"] == "lc1"

    time.sleep(0.3)  # null backend finishes after duration_ms=150
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    pb = r.get_json()["data"]["playback"]
    assert pb["status"] == C.PB_COMPLETED
    assert pb["backend"] == "null"


def test_lifecycle_position_and_percent(runtime_client):
    _upload(runtime_client)
    runtime_client.post("/api/v1/playback/play",
                        json={"asset_id": "lc1"}, headers=AUTH)
    time.sleep(0.05)
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    pb = r.get_json()["data"]["playback"]
    if pb["status"] == C.PB_ACTIVE:
        assert pb["position_ms"] is not None
        assert pb["percent_complete"] is not None
        assert 0 <= pb["percent_complete"] <= 100
    assert pb["duration_ms"] == 150


def test_lifecycle_missing_asset(runtime_client):
    r = runtime_client.post("/api/v1/playback/play",
                            json={"asset_id": "ghost"}, headers=AUTH)
    assert r.status_code == 404
    pb = r.get_json()
    assert pb["error"]["code"] == C.ERR_ASSET_MISSING


def test_stop_marks_stopped(runtime_client):
    _upload(runtime_client)
    runtime_client.post("/api/v1/playback/play",
                        json={"asset_id": "lc1", "loop": True}, headers=AUTH)
    runtime_client.post("/api/v1/playback/stop", headers=AUTH)
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    assert r.get_json()["data"]["playback"]["status"] == C.PB_STOPPED


def test_rapid_successive_commands(runtime_client):
    _upload(runtime_client)
    for _ in range(3):
        r = runtime_client.post("/api/v1/playback/play",
                                json={"asset_id": "lc1"}, headers=AUTH)
        assert r.status_code == 200
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    assert r.get_json()["data"]["playback"]["status"] in \
        (C.PB_STARTING, C.PB_ACTIVE, C.PB_COMPLETED)


def test_status_includes_maintenance_and_animation(runtime_client):
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    d = r.get_json()["data"]
    assert "playback" in d and "maintenance" in d and "animation" in d
    assert d["maintenance"] is False


def test_diagnostics_extended(runtime_client):
    r = runtime_client.get("/api/v1/diagnostics", headers=AUTH)
    d = r.get_json()["data"]
    for key in ("cpu_percent", "memory_percent", "storage_free_mb",
                "backend", "display", "playback", "last_command"):
        assert key in d
