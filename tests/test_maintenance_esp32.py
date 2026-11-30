"""Maintenance mode, screenshot auth, ESP32 simulation, display config API."""

from shared import constants as C
from tests.conftest import AUTH


# -- maintenance ---------------------------------------------------------------

def test_maintenance_lifecycle(runtime_client):
    r = runtime_client.post("/api/v1/system/maintenance", headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["state"] == C.STATE_MAINTENANCE

    # sensor events suppressed while in maintenance
    r = runtime_client.post("/api/v1/events/simulate",
                            json={"event": "presence"}, headers=AUTH)
    assert r.get_json()["data"].get("suppressed") == "maintenance"

    r = runtime_client.post("/api/v1/system/resume", headers=AUTH)
    assert r.get_json()["data"]["state"] == C.STATE_DORMANT


def test_maintenance_releases_surface(runtime_ctx):
    runtime_ctx.enter_maintenance()
    assert runtime_ctx.media._surface_released is True
    runtime_ctx.exit_maintenance()
    assert runtime_ctx.sm.state == C.STATE_DORMANT


# -- screenshot -----------------------------------------------------------------

def test_screenshot_requires_auth(runtime_client):
    r = runtime_client.get("/api/v1/display/screenshot")
    assert r.status_code == 401


def test_screenshot_graceful(runtime_client):
    """On a dev box without grim/imagemagick/ffmpeg → 503 capture_failed,
    or PNG bytes if a tool happens to exist. Either is honest."""
    r = runtime_client.get("/api/v1/display/screenshot", headers=AUTH)
    if r.status_code == 503:
        assert r.get_json()["error"]["code"] == C.ERR_CAPTURE_FAILED
    else:
        assert r.status_code == 200
        assert r.mimetype == "image/png"
        assert r.headers.get("X-Capture-Method")


# -- display config ---------------------------------------------------------

def test_display_config_roundtrip(runtime_client):
    r = runtime_client.post("/api/v1/display/config", headers=AUTH,
                            json={"scaling_mode": "fill",
                                  "scale_percent": 125, "offset_x": 40})
    assert r.status_code == 200
    cfg = r.get_json()["data"]["configured"]
    assert cfg["scaling_mode"] == "fill" and cfg["scale_percent"] == 125
    assert cfg["offset_x"] == 40

    r = runtime_client.get("/api/v1/display/config", headers=AUTH)
    assert r.get_json()["data"]["configured"]["scaling_mode"] == "fill"


def test_display_config_validation(runtime_client):
    r = runtime_client.post("/api/v1/display/config", headers=AUTH,
                            json={"scaling_mode": "bogus"})
    assert r.status_code == 400


def test_display_status(runtime_client):
    r = runtime_client.get("/api/v1/display/status", headers=AUTH)
    d = r.get_json()["data"]
    assert "detected" in d and "configured" in d


# -- esp32 -----------------------------------------------------------------

def test_esp32_simulated_presence(runtime_client):
    runtime_client.post("/api/v1/playback/black", headers=AUTH)
    r = runtime_client.post("/api/v1/esp32/simulate",
                            json={"event": "presence_detected"}, headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["state"] == C.STATE_AWAKENING


def test_esp32_bad_event(runtime_client):
    r = runtime_client.post("/api/v1/esp32/simulate",
                            json={"event": "laser_beam"}, headers=AUTH)
    assert r.status_code == 400


def test_esp32_zones_and_commands(runtime_client):
    r = runtime_client.post("/api/v1/esp32/command", headers=AUTH,
                            json={"command": "set_scene", "zone": "halo",
                                  "params": {"scene": "idle_pulse"}})
    assert r.status_code == 200
    r = runtime_client.get("/api/v1/esp32/status", headers=AUTH)
    zones = r.get_json()["data"]["zones"]
    assert zones["halo"]["scene"] == "idle_pulse"
    assert zones["glass_leds"]["scene"] == "off"  # other zone untouched

    r = runtime_client.post("/api/v1/esp32/command", headers=AUTH,
                            json={"command": "lighting_dormant"})
    zones = runtime_client.get("/api/v1/esp32/status",
                               headers=AUTH).get_json()["data"]["zones"]
    assert all(z["scene"] == "off" for z in zones.values())


def test_esp32_bad_zone(runtime_client):
    r = runtime_client.post("/api/v1/esp32/command", headers=AUTH,
                            json={"command": "set_scene", "zone": "moon",
                                  "params": {}})
    assert r.status_code == 400


def test_lighting_cue_fires_on_state(runtime_client):
    """Character profile lighting cue → esp32 command on state entry."""
    profile = {
        "character_id": "orion",
        "library": {},
        "lighting": {"IDLE": {"zone": "halo", "scene": "idle_pulse"}},
    }
    runtime_client.post("/api/v1/characters/deploy",
                        json={"profile": profile}, headers=AUTH)
    runtime_client.post("/api/v1/character/select",
                        json={"character_id": "orion"}, headers=AUTH)
    runtime_client.post("/api/v1/animation/state",
                        json={"state": "IDLE"}, headers=AUTH)
    zones = runtime_client.get("/api/v1/esp32/status",
                               headers=AUTH).get_json()["data"]["zones"]
    assert zones["halo"]["scene"] == "idle_pulse"
