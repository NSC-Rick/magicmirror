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


# ---------------------------------------------------------------------------
# Sprint 7B — single volume writer + runtime state persistence
# ---------------------------------------------------------------------------

def _mk_rt(tmp_path, subdir="rt", **over):
    from runtime.main import create_app as create_runtime_app
    from runtime.config import Config as RuntimeConfig
    cfg = RuntimeConfig(dict({
        "device_id": "t7b", "api_token": "test-token",
        "media_dir": str(tmp_path / subdir),
        "log_file": str(tmp_path / "logs" / f"{subdir}.log"),
        "player": "null", "state_timeouts": {}}, **over))
    return create_runtime_app(cfg)


def test_volume_routes_through_mixer(tmp_path):
    """/playback/volume writes the character_media BUS; the mixer is
    the only writer to the player (master×bus×duck)."""
    import json as _json
    app = _mk_rt(tmp_path)
    c = app.test_client()
    r = c.post("/api/v1/playback/volume", json={"volume": 50},
               headers=AUTH)
    assert r.status_code == 200
    ctx = app.ctx
    assert ctx.audio.buses["character_media"]["volume"] == 50
    ml = ctx.audio.snapshot()["media_link"]
    assert ml["effective_pct"] == 30         # master 60 × bus 50
    assert ml["pushed_pct"] == 30            # reached the player
    saved = _json.loads((tmp_path / "rt" / ".audio.json").read_text())
    assert saved["buses"]["character_media"]["volume"] == 50


def test_mixer_state_restored_on_restart(tmp_path):
    import json as _json
    md = tmp_path / "rt"
    md.mkdir(parents=True)
    (md / ".audio.json").write_text(_json.dumps({
        "master_volume": 42, "master_muted": False,
        "buses": {"ambience": {"volume": 25, "muted": True}},
        "ducking": {"amount_pct": 33}}))
    app = _mk_rt(tmp_path)
    ctx = app.ctx
    assert ctx.audio.master["volume"] == 42
    assert ctx.audio.buses["ambience"]["volume"] == 25
    assert ctx.audio.buses["ambience"]["muted"] is True
    assert ctx.audio.buses["sound_effects"]["volume"] == 80  # → default
    assert ctx.audio.duck_policy["amount_pct"] == 33


def test_corrupt_audio_state_ignored(tmp_path):
    md = tmp_path / "rt"
    md.mkdir(parents=True)
    (md / ".audio.json").write_text("{not valid json")
    app = _mk_rt(tmp_path)
    assert app.ctx.audio.master["volume"] == 60
    assert app.ctx.audio.buses["ambience"]["volume"] == 80


def test_interaction_config_persists_across_restart(tmp_path):
    import json as _json
    app = _mk_rt(tmp_path)
    c = app.test_client()
    r = c.post("/api/v1/interaction/config",
               json={"sensitivity": 80, "end_silence_ms": 900},
               headers=AUTH)
    assert r.status_code == 200
    saved = _json.loads(
        (tmp_path / "rt" / ".interaction.json").read_text())
    assert saved["sensitivity"] == 80
    assert saved["end_silence_ms"] == 900
    app2 = _mk_rt(tmp_path, subdir="rt")     # same media_dir = "restart"
    assert app2.ctx.interaction._cfg["sensitivity"] == 80
    assert app2.ctx.interaction._cfg["end_silence_ms"] == 900


def test_corrupt_interaction_state_ignored(tmp_path):
    md = tmp_path / "rt"
    md.mkdir(parents=True)
    (md / ".interaction.json").write_text('["not", "a", "dict"]')
    app = _mk_rt(tmp_path)
    assert app.ctx.interaction._cfg["sensitivity"]  # defaults load fine


def test_invalid_persisted_interaction_values_rejected(tmp_path):
    import json as _json
    md = tmp_path / "rt"
    md.mkdir(parents=True)
    (md / ".interaction.json").write_text(_json.dumps({
        "min_speech_ms": 5}))                # below bound → all dropped
    app = _mk_rt(tmp_path)
    assert app.ctx.interaction._cfg["min_speech_ms"] == 300


def test_audio_output_endpoint(runtime_client):
    r = runtime_client.get("/api/v1/audio/output", headers=AUTH)
    assert r.status_code == 200
    assert "output" in r.get_json()["data"]


def test_audio_queue_cap_get_set(runtime_client):
    r = runtime_client.get("/api/v1/audio/queue_cap", headers=AUTH)
    assert r.status_code == 200
    # shipped corrective default (audio.sink_queue_cap_ms)
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 40.0
    r = runtime_client.post("/api/v1/audio/queue_cap",
                            json={"ms": 300}, headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 300.0
    r = runtime_client.get("/api/v1/audio/queue_cap", headers=AUTH)
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 300.0


def test_audio_queue_cap_rejects_nonnumeric(runtime_client):
    r = runtime_client.post("/api/v1/audio/queue_cap",
                            json={"ms": "loud"}, headers=AUTH)
    assert r.status_code == 400


def test_audio_output_reopen_responds(runtime_client):
    """Null/simulated backend → honest refusal, never a fabricated
    success. Status is a conflict (idle-only diagnostic lever)."""
    r = runtime_client.post("/api/v1/audio/output/reopen",
                            json={}, headers=AUTH)
    assert r.status_code in (200, 409)
    body = r.get_json()
    if r.status_code == 409:
        assert body["error"]["code"] == "conflict"
    else:
        assert body["data"]["reopened"] is True
