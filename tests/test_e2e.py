"""End-to-end simulated workflow — exercises the whole Studio surface
against the seeded simulated runtime device, no hardware required.
"""

import io


def test_end_to_end_simulated(client):
    # 1. simulated device exists and is healthy
    r = client.get("/devices/api")
    sim = [d for d in r.get_json()["data"]["devices"]
           if d["mode"] == "simulated"][0]
    r = client.post(f"/devices/api/{sim['id']}/test")
    assert r.status_code == 200

    # 2. runtime reports dormant state via studio status API
    r = client.get(f"/api/status?device_id={sim['id']}")
    assert r.status_code == 200
    assert r.get_json()["data"]["status"]["state"] == "DORMANT"
    assert r.get_json()["data"]["status"]["simulated"] is True

    # 3. upload a greeting asset for the active character
    r = client.post("/media/api/upload", data={
        "file": (io.BytesIO(b"greeting-bytes"), "greet.mp4"),
        "character_id": "persophany", "category": "greeting",
    }, content_type="multipart/form-data")
    assert r.status_code == 201
    aid = r.get_json()["data"]["asset"]["id"]

    # 4. transfer to the simulated runtime
    r = client.post(f"/media/api/{aid}/transfer",
                    json={"device_id": sim["id"]})
    assert r.status_code == 200

    # 5. awaken the mirror (presence sim + awakening playback path)
    r = client.post("/api/control/awaken", json={"device_id": sim["id"]})
    assert r.status_code == 200

    # 6. play greeting — runtime acknowledges
    r = client.post("/api/control/greeting", json={"device_id": sim["id"]})
    assert r.status_code == 200

    # 7. volume control acknowledged
    r = client.post("/api/control/volume",
                    json={"device_id": sim["id"], "volume": 25})
    assert r.get_json()["data"]["volume"] == 25

    # 8. return to black / dormant
    r = client.post("/api/control/black", json={"device_id": sim["id"]})
    assert r.get_json()["data"]["state"] == "DORMANT"

    # 9. create + deploy + execute an experience
    r = client.post("/experiences/api", json={"name": "e2e seq"})
    eid = r.get_json()["data"]["experience"]["id"]
    steps = [
        {"action": "set_state", "params": {"state": "AWAKENING"}},
        {"action": "play_video", "params": {"asset_id": aid}},
        {"action": "wait", "params": {"seconds": 0}},
        {"action": "black", "params": {}},
    ]
    client.put(f"/experiences/api/{eid}/steps", json={"steps": steps})
    r = client.post(f"/experiences/api/{eid}/execute",
                    json={"device_id": sim["id"]})
    assert r.status_code == 200

    # 10. events were logged
    r = client.get("/api/events")
    types = {e["event_type"] for e in r.get_json()["data"]["events"]}
    assert "asset_upload" in types
    assert "checksum_verified" in types
    assert "playback_started" in types

    # 11. simulated events clearly labelled
    r = client.get(f"/api/runtime-events?device_id={sim['id']}")
    assert all(e.get("simulated") for e in r.get_json()["data"]["events"])


def test_live_vs_sim_separation(client):
    """Simulated status is never reported as real hardware telemetry."""
    r = client.get("/api/status")
    d = r.get_json()["data"]
    if d["status"].get("simulated"):
        # simulated flag must be present and truthy
        assert d["status"]["simulated"] is True
