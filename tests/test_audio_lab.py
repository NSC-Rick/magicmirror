"""v0.5.2 — Audio Lab stabilization: device capability filtering,
mixer contract, and frontend-integration regression guards.

The v0.5.0 defect was a JS identifier collision (function `mixer()`
shadowed the `id="mixer"` element, so `mixer.innerHTML=` wrote to the
function object and the UI stayed on "connecting…") plus an
unfiltered device picker that let users point the mixer at an ESP32.
"""
import re

from shared import constants as C


def _devices(client):
    return client.get("/devices/api").get_json()["data"]["devices"]


def _sim_runtime(client):
    for d in _devices(client):
        if d["device_type"] == "runtime" and d["mode"] == "simulated":
            return d["id"]
    raise AssertionError("no simulated runtime device")


def _esp32(client, name="FX-NoAudio"):
    r = client.post("/esp32/api/register", json={
        "name": name, "host": "", "port": 80, "api_token": "tok",
        "simulated": True})
    assert r.status_code == 201
    return r.get_json()["data"]["device"]["id"]


# -- device selection ---------------------------------------------------------

def test_page_excludes_esp32_from_capable_options(client):
    did = _esp32(client)
    html = client.get("/audio/").get_data(as_text=True)
    # the esp32 option exists but is disabled with its reason shown
    m = re.search(
        r'<option value="' + did + r'"[^>]*>(.*?)</option>', html, re.S)
    assert m, "esp32 device missing from picker entirely"
    assert "disabled" in m.group(0)
    assert "no audio" in m.group(0)


def test_page_defaults_to_capable_runtime(client):
    _esp32(client)
    sid = _sim_runtime(client)
    html = client.get("/audio/").get_data(as_text=True)
    m = re.search(
        r'<option value="' + sid + r'"[^>]*>(.*?)</option>', html, re.S)
    assert "selected" in m.group(0)
    assert "simulated" in m.group(0)


def test_legacy_runtime_marked_incompatible(client, db):
    from studio.models import Device
    d = Device(name="Old Mirror", mode="live", host="10.0.0.9",
               port=8080, device_type="runtime", runtime_version="0.4.0")
    db.session.add(d)
    db.session.commit()
    html = client.get("/audio/").get_data(as_text=True)
    m = re.search(
        r'<option value="' + d.id + r'"[^>]*>(.*?)</option>', html, re.S)
    assert "disabled" in m.group(0)
    assert "incompatible" in m.group(0)


def test_unversioned_live_runtime_allowed_unverified(client, db):
    from studio.models import Device
    d = Device(name="New Mirror", mode="live", host="10.0.0.10",
               port=8080, device_type="runtime")
    db.session.add(d)
    db.session.commit()
    html = client.get("/audio/").get_data(as_text=True)
    m = re.search(
        r'<option value="' + d.id + r'"[^>]*>(.*?)</option>', html, re.S)
    assert "disabled" not in m.group(0)
    assert "unverified" in m.group(0)


# -- API contract ---------------------------------------------------------------

def test_status_sim_runtime_full_snapshot(client):
    sid = _sim_runtime(client)
    r = client.get(f"/audio/api/status?device_id={sid}")
    assert r.status_code == 200
    a = r.get_json()["data"]["audio"]
    for key in ("backend", "simulated", "master", "buses", "duck_pct",
                "duck_policy", "ceiling", "output_devices", "instances"):
        assert key in a, f"snapshot missing {key}"
    assert a["simulated"] is True
    assert set(a["buses"]) == set(C.AUDIO_BUSES) - {C.AUDIO_BUS_MASTER}


def test_status_esp32_rejected_cleanly(client):
    did = _esp32(client)
    r = client.get(f"/audio/api/status?device_id={did}")
    assert r.status_code == 422
    e = r.get_json()["error"]
    assert e["code"] == "audio_unsupported"
    assert "no audio engine" in e["message"]


def test_status_legacy_runtime_rejected(client, db):
    from studio.models import Device
    d = Device(name="Old Mirror", mode="live", host="10.0.0.9",
               port=8080, device_type="runtime", runtime_version="0.3.0")
    db.session.add(d)
    db.session.commit()
    r = client.get(f"/audio/api/status?device_id={d.id}")
    assert r.status_code == 422
    assert "v0.3.0" in r.get_json()["error"]["message"]


def test_mixer_actions_on_sim_runtime(client):
    sid = _sim_runtime(client)
    for action, body in [
        ("volume", {"bus": "music", "level": 55}),
        ("mute", {"bus": "ambience", "muted": True}),
        ("ducking", {"policy": {"enabled": True, "amount_pct": 40}}),
        ("stop_all", {}),
    ]:
        r = client.post("/audio/api/mixer",
                        json={"device_id": sid, "action": action,
                              **body})
        assert r.status_code == 200, f"{action}: {r.get_json()}"
    a = client.get(
        f"/audio/api/status?device_id={sid}").get_json()["data"]["audio"]
    assert a["buses"]["music"]["volume"] == 55
    assert a["buses"]["ambience"]["muted"] is True
    assert a["duck_policy"]["amount_pct"] == 40


def test_mixer_rejects_esp32(client):
    did = _esp32(client)
    r = client.post("/audio/api/mixer",
                    json={"device_id": did, "action": "volume",
                          "bus": "music", "level": 50})
    assert r.status_code == 422
    assert r.get_json()["error"]["code"] == "audio_unsupported"


def test_test_playback_on_sim(client):
    sid = _sim_runtime(client)
    r = client.post("/audio/api/test",
                    json={"device_id": sid, "bus": "sound_effects",
                          "duration_s": 2})
    assert r.status_code == 200
    assert r.get_json()["data"]["simulated"] is True
    a = client.get(
        f"/audio/api/status?device_id={sid}").get_json()["data"]["audio"]
    assert any(i["bus"] == "sound_effects" for i in a["instances"])


def test_presets_roundtrip(client):
    r = client.post("/audio/api/presets", json={
        "name": "quiet_night", "description": "low everything",
        "definition": {"buses": {"music": 20, "ambience": 30},
                       "ducking": {"enabled": True, "amount_pct": 70}}})
    assert r.status_code == 201
    pid = r.get_json()["data"]["preset"]["id"]
    got = client.get("/audio/api/presets").get_json()["data"]["presets"]
    p = [x for x in got if x["id"] == pid][0]
    assert p["definition"]["buses"]["music"] == 20
    assert p["definition"]["ducking"]["amount_pct"] == 70


# -- frontend integration guards -------------------------------------------------

def test_template_has_six_channel_strips(client):
    html = client.get("/audio/").get_data(as_text=True)
    for b in C.AUDIO_BUSES:
        assert f'id="strip_{b}"' in html
        assert C.AUDIO_BUS_LABELS[b] in html


def test_template_no_id_function_collision(client):
    """The v0.5.0 bug: function mixer() shadowed #mixer element."""
    html = client.get("/audio/").get_data(as_text=True)
    assert 'id="mixer"' not in html
    assert "function mixer(" not in html
    assert "mixerCmd(" in html
    assert 'id="mixerBox"' in html


def test_template_poll_guard_present(client):
    """Polling must not overwrite faders under the user's pointer."""
    html = client.get("/audio/").get_data(as_text=True)
    assert "adjusting" in html
    assert "devSel.addEventListener('change'" in html


def test_template_inputs_themed(client):
    """v0.5.0 defect: untyped <input> missed the dark-theme selector."""
    html = client.get("/audio/").get_data(as_text=True)
    for inp in re.findall(r"<input[^>]*id=\"pr_\w+\"[^>]*>", html):
        assert 'type=' in inp


def test_monitor_excludes_esp32(client):
    _esp32(client, "FX-Mon")
    html = client.get("/experiences/monitor").get_data(as_text=True)
    assert "FX-Mon" not in html


def test_monitor_api_rejects_esp32(client):
    did = _esp32(client)
    r = client.get(f"/experiences/api/monitor?device_id={did}")
    assert r.status_code == 422
    assert r.get_json()["error"]["code"] == "unsupported_device"


# -- P1B/P1C sink-queue diagnostics --------------------------------------------

def test_output_endpoint_sim_runtime(client):
    sid = _sim_runtime(client)
    r = client.get(f"/audio/api/output?device_id={sid}")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ok"] and d["data"]["simulated"] is True


def test_output_reopen_sim_runtime(client):
    sid = _sim_runtime(client)
    r = client.post("/audio/api/output/reopen",
                    json={"device_id": sid})
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["simulated"] is True
    assert d["reopened"] in (True, False)      # honest value either way


def test_queue_cap_get_set_sim_runtime(client):
    sid = _sim_runtime(client)
    r = client.get(f"/audio/api/queue_cap?device_id={sid}")
    assert r.status_code == 200
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 0.0
    r = client.post("/audio/api/queue_cap",
                    json={"device_id": sid, "ms": 250})
    assert r.status_code == 200
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 250.0
    r = client.get(f"/audio/api/queue_cap?device_id={sid}")
    assert r.get_json()["data"]["sink_queue_cap_ms"] == 250.0


def test_output_esp32_rejected_cleanly(client):
    did = _esp32(client, name="FX-NoOutput")
    r = client.get(f"/audio/api/output?device_id={did}")
    assert r.status_code == 422
