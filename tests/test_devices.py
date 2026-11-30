def test_seeded_simulated_device(client):
    r = client.get("/devices/api")
    devices = r.get_json()["data"]["devices"]
    sim = [d for d in devices if d["mode"] == "simulated"]
    assert sim, "expected a seeded simulated device"
    assert "api_token" not in sim[0]  # tokens never leak in list view


def test_register_live_device_requires_host(client):
    r = client.post("/devices/api", json={"name": "Pi", "mode": "live"})
    assert r.status_code == 400


def test_register_live_device(client):
    r = client.post("/devices/api", json={
        "name": "Pi Mirror", "mode": "live", "host": "192.168.1.50",
        "port": 8080, "orientation": "portrait"})
    assert r.status_code == 201
    d = r.get_json()["data"]["device"]
    assert d["api_token"]  # generated token returned once at creation
    assert d["orientation"] == "portrait"


def test_update_and_delete_device(client):
    r = client.post("/devices/api", json={"name": "Tmp", "mode": "simulated"})
    did = r.get_json()["data"]["device"]["id"]
    r = client.put(f"/devices/api/{did}", json={"name": "Renamed"})
    assert r.get_json()["data"]["device"]["name"] == "Renamed"
    r = client.delete(f"/devices/api/{did}")
    assert r.status_code == 200


def test_simulated_device_test_connection(client):
    r = client.get("/devices/api")
    sim = [d for d in r.get_json()["data"]["devices"]
           if d["mode"] == "simulated"][0]
    r = client.post(f"/devices/api/{sim['id']}/test")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["health"]["simulated"] is True


def test_live_device_test_connection_fails_gracefully(client):
    r = client.post("/devices/api", json={
        "name": "Offline Pi", "mode": "live", "host": "192.0.2.1",
        "port": 8080})
    did = r.get_json()["data"]["device"]["id"]
    r = client.post(f"/devices/api/{did}/test")
    assert r.status_code == 502  # unreachable, reported not faked
