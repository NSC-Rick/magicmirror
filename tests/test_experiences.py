import io


def _create(client, name="seq"):
    r = client.post("/experiences/api", json={"name": name})
    assert r.status_code == 201
    return r.get_json()["data"]["experience"]["id"]


def test_experience_crud(client):
    eid = _create(client)
    r = client.put(f"/experiences/api/{eid}", json={"description": "d"})
    assert r.get_json()["data"]["experience"]["description"] == "d"
    r = client.post(f"/experiences/api/{eid}/duplicate")
    assert r.status_code == 201
    steps = r.get_json()["data"]["experience"]["steps"]
    assert steps == []
    r = client.delete(f"/experiences/api/{eid}")
    assert r.status_code == 200


def test_steps_replace_and_reorder(client):
    eid = _create(client)
    steps = [
        {"action": "set_state", "params": {"state": "AWAKENING"}},
        {"action": "wait", "params": {"seconds": 1}},
        {"action": "set_state", "params": {"state": "DORMANT"}},
    ]
    r = client.put(f"/experiences/api/{eid}/steps", json={"steps": steps})
    assert r.status_code == 200
    saved = r.get_json()["data"]["experience"]["steps"]
    assert [s["action"] for s in saved] == \
        ["set_state", "wait", "set_state"]
    assert saved[0]["order_index"] == 0

    # invalid action rejected
    r = client.put(f"/experiences/api/{eid}/steps",
                   json={"steps": [{"action": "hack", "params": {}}]})
    assert r.status_code == 400


def test_validation_missing_asset(client):
    eid = _create(client)
    steps = [{"action": "play_video", "params": {"asset_id": "ghost"}}]
    client.put(f"/experiences/api/{eid}/steps", json={"steps": steps})
    r = client.get(f"/experiences/api/{eid}/validate")
    d = r.get_json()["data"]
    assert d["valid"] is False and d["problems"]


def test_validation_bad_state_and_volume(client):
    eid = _create(client)
    steps = [{"action": "set_state", "params": {"state": "NOPE"}},
             {"action": "set_volume", "params": {"volume": 200}}]
    client.put(f"/experiences/api/{eid}/steps", json={"steps": steps})
    r = client.get(f"/experiences/api/{eid}/validate")
    problems = r.get_json()["data"]["problems"]
    assert len(problems) == 2


def test_execute_on_simulated(client):
    """Experience executes against the seeded simulated device."""
    eid = _create(client)
    steps = [
        {"action": "set_state", "params": {"state": "AWAKENING"}},
        {"action": "set_volume", "params": {"volume": 30}},
        {"action": "black", "params": {}},
    ]
    client.put(f"/experiences/api/{eid}/steps", json={"steps": steps})
    r = client.post(f"/experiences/api/{eid}/deploy")
    assert r.status_code == 200
    r = client.post(f"/experiences/api/{eid}/execute")
    assert r.status_code == 200

    # invalid experiences can't deploy
    eid2 = _create(client, "bad")
    client.put(f"/experiences/api/{eid2}/steps",
               json={"steps": [{"action": "play_video",
                                "params": {"asset_id": "missing"}}]})
    r = client.post(f"/experiences/api/{eid2}/deploy")
    assert r.status_code == 400
