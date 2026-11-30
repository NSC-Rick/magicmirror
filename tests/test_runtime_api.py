import hashlib
import io

from tests.conftest import AUTH


def test_auth_required(runtime_client):
    r = runtime_client.get("/api/v1/status")
    assert r.status_code == 401
    r = runtime_client.get("/api/v1/status",
                           headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


def test_health(runtime_client):
    r = runtime_client.get("/api/v1/health", headers=AUTH)
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["status"] == "ok" and d["device_id"] == "test-mirror"


def test_status_dormant(runtime_client):
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    assert r.get_json()["data"]["state"] == "DORMANT"


def test_volume_validation(runtime_client):
    r = runtime_client.post("/api/v1/playback/volume",
                            json={"volume": 150}, headers=AUTH)
    assert r.status_code == 400
    r = runtime_client.post("/api/v1/playback/volume",
                            json={"volume": 42}, headers=AUTH)
    assert r.get_json()["data"]["volume"] == 42


def test_play_missing_asset(runtime_client):
    r = runtime_client.post("/api/v1/playback/play",
                            json={"asset_id": "nope"}, headers=AUTH)
    assert r.status_code == 404
    assert r.get_json()["error"]["code"] == "asset_missing"


def test_upload_and_checksum(runtime_client):
    payload = b"video-bytes-123"
    good = hashlib.sha256(payload).hexdigest()
    r = runtime_client.post("/api/v1/assets/upload", headers=AUTH, data={
        "asset_id": "vid1", "checksum_sha256": good,
        "file": (io.BytesIO(payload), "v.mp4"),
    }, content_type="multipart/form-data")
    assert r.status_code == 201
    assert r.get_json()["data"]["checksum_verified"] is True

    # bad checksum rejected
    r = runtime_client.post("/api/v1/assets/upload", headers=AUTH, data={
        "asset_id": "vid2", "checksum_sha256": "0" * 64,
        "file": (io.BytesIO(payload), "v.mp4"),
    }, content_type="multipart/form-data")
    assert r.status_code == 422

    # play the uploaded asset
    r = runtime_client.post("/api/v1/playback/play",
                            json={"asset_id": "vid1"}, headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["state"] == "AWAKENING"


def test_black_and_dormant(runtime_client):
    runtime_client.post("/api/v1/playback/black", headers=AUTH)
    r = runtime_client.get("/api/v1/status", headers=AUTH)
    assert r.get_json()["data"]["state"] == "DORMANT"


def test_duplicate_command_protection(runtime_client):
    h = dict(AUTH, **{"X-Command-ID": "cmd-1"})
    r1 = runtime_client.post("/api/v1/playback/volume",
                             json={"volume": 50}, headers=h)
    assert r1.status_code == 200
    r2 = runtime_client.post("/api/v1/playback/volume",
                             json={"volume": 51}, headers=h)
    assert r2.status_code == 409
    assert r2.get_json()["error"]["code"] == "duplicate_command"


def test_correlation_id_echo(runtime_client):
    h = dict(AUTH, **{"X-Correlation-ID": "corr-9"})
    r = runtime_client.get("/api/v1/health", headers=h)
    assert r.get_json()["correlation_id"] == "corr-9"


def test_simulated_events(runtime_client):
    r = runtime_client.post("/api/v1/events/simulate",
                            json={"event": "presence"}, headers=AUTH)
    assert r.get_json()["data"]["state"] == "AWAKENING"


def test_experience_deploy_execute(runtime_client):
    exp = {"id": "e1", "name": "test",
           "steps": [{"action": "set_state", "params": {"state": "IDLE"}},
                     {"action": "wait", "params": {"seconds": 0}},
                     {"action": "set_state",
                      "params": {"state": "DORMANT"}}]}
    r = runtime_client.post("/api/v1/experiences/deploy",
                            json={"experience": exp}, headers=AUTH)
    assert r.status_code == 200
    r = runtime_client.post("/api/v1/experiences/execute",
                            json={"experience_id": "e1"}, headers=AUTH)
    assert r.status_code == 202
    import time
    time.sleep(0.4)
    r = runtime_client.post("/api/v1/experiences/stop", headers=AUTH)
    assert r.status_code == 200


def test_no_shell_endpoint(runtime_client):
    """Runtime API must not expose any shell/exec surface."""
    r = runtime_client.post("/api/v1/system/exec",
                            json={"cmd": "id"}, headers=AUTH)
    assert r.status_code == 404
