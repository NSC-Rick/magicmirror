"""Sprint 3 — ESP32 device registry, contract, config validation,
safety and simulator parity."""
import uuid

from studio.extensions import db as studio_db
from studio.models import Device
from studio.services.esp32_client import (get_esp32, validate_outputs,
                                          validate_zone_map)


def _esp32(client, live=False):
    r = client.post("/esp32/api/register", json={
        "name": "FX-Test", "host": "192.168.1.99" if live else "",
        "port": 80, "api_token": "tok", "simulated": not live})
    assert r.status_code == 201
    return r.get_json()["data"]["device"]["id"]


def test_register_and_device_type(client):
    did = _esp32(client)
    d = client.get("/devices/api").get_json()["data"]["devices"]
    dev = [x for x in d if x["id"] == did][0]
    assert dev["device_type"] == "esp32"
    assert dev["commissioning_status"] == "uncommissioned"


def test_existing_devices_migrate_as_runtime(client):
    devices = client.get("/devices/api").get_json()["data"]["devices"]
    sim = [d for d in devices if d["mode"] == "simulated"
           and d["device_type"] != "esp32"]
    assert sim and sim[0]["device_type"] == "runtime"


def test_test_connection_commissions(client):
    did = _esp32(client)
    r = client.post(f"/esp32/api/{did}/test-connection")
    d = r.get_json()["data"]
    assert d["compatible"] is True and d["simulated"] is True
    dev = [x for x in client.get("/devices/api").get_json()["data"]
           ["devices"] if x["id"] == did][0]
    assert dev["commissioning_status"] == "commissioned"
    assert dev["firmware_version"].startswith("sim-fw")


def test_capabilities_and_diagnostics(client):
    did = _esp32(client)
    caps = client.get(f"/esp32/api/{did}/capabilities").get_json()["data"]
    assert "chase" in caps["effects"] and caps["simulated"] is True
    diag = client.get(f"/esp32/api/{did}/diagnostics").get_json()["data"]
    assert diag["config_revision"] == 0


def test_gpio_validation(client):
    errs = validate_outputs([{"id": "a", "gpio": 7, "type": "addressable",
                              "chipset": "ws2812b", "pixels": 30}])
    assert any("flash" in e for e in errs)
    errs = validate_outputs([
        {"id": "a", "gpio": 18, "type": "addressable", "pixels": 30},
        {"id": "b", "gpio": 18, "type": "addressable", "pixels": 30}])
    assert any("also used" in e for e in errs)
    assert validate_outputs([{"id": "a", "gpio": 18, "pixels": 60}]) == []


def test_config_apply_and_revision(client):
    did = _esp32(client)
    r = client.post(f"/esp32/api/{did}/config", json={
        "outputs": [{"id": "out1", "gpio": 18, "type": "addressable",
                     "chipset": "ws2812b", "pixels": 60,
                     "color_order": "GRB"}],
        "zone_map": [{"zone_id": "zone-perimeter", "output_id": "out1",
                      "start": 0, "end": 59}]})
    assert r.status_code == 200
    assert r.get_json()["data"]["revision"] == 1
    with client.application.app_context():
        d = studio_db.session.get(Device, did)
        assert d.config_state == "synced"
    # invalid config -> rejected, last-good retained
    r = client.post(f"/esp32/api/{did}/config", json={
        "outputs": [{"id": "bad", "gpio": 6, "pixels": 10}],
        "zone_map": []})
    assert r.status_code == 400
    r = client.get(f"/esp32/api/{did}/config")
    assert r.get_json()["data"]["outputs"][0]["id"] == "out1"


def test_zone_map_overlap(client):
    outs = [{"id": "o1"}]
    errs = validate_zone_map([
        {"zone_id": "z1", "output_id": "o1", "start": 0, "end": 30},
        {"zone_id": "z2", "output_id": "o1", "start": 10, "end": 40}], outs)
    assert errs
    assert not validate_zone_map([
        {"zone_id": "z1", "output_id": "o1", "start": 0, "end": 30,
         "shared": True},
        {"zone_id": "z2", "output_id": "o1", "start": 10, "end": 40,
         "shared": True}], outs)


def test_play_unsupported_and_alloff(client):
    did = _esp32(client)
    # configure an output first
    client.post(f"/esp32/api/{did}/config", json={
        "outputs": [{"id": "o1", "gpio": 18, "pixels": 30}],
        "zone_map": []})
    r = client.post(f"/esp32/api/{did}/play", json={
        "effect_type": "chase", "target": {"output_id": "o1"},
        "params": {"color": "#00D4FF"}})
    assert r.status_code == 200
    r = client.post(f"/esp32/api/{did}/play", json={
        "effect_type": "multicolor_sparkle",
        "target": {"output_id": "o1"}, "params": {}})
    assert r.status_code == 400  # unsupported — never substituted
    r = client.post(f"/esp32/api/{did}/alloff")
    assert r.get_json()["data"]["latched"] is True
    st = client.get(f"/esp32/api/{did}/state").get_json()["data"]
    assert st["effects"] == [] and st["all_off"] is True


def test_hwtest_patterns(client):
    did = _esp32(client)
    r = client.post(f"/esp32/api/{did}/test",
                    json={"pattern": "first_last"})
    assert r.status_code == 200
    r = client.post(f"/esp32/api/{did}/test", json={"pattern": "nope"})
    assert r.status_code == 400


def test_restart_safe_state(client):
    did = _esp32(client)
    r = client.post(f"/esp32/api/{did}/restart")
    assert r.status_code == 200
    sim = get_esp32(studio_db.session.get(Device, did)) \
        if False else None  # singleton check via state instead
    st = client.get(f"/esp32/api/{did}/state").get_json()["data"]
    assert st["all_off"] is True
