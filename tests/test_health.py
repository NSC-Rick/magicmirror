"""Sprint 6 — System Health & Diagnostics Engine.

Covers the contract, engine collection/assessment, ESP32 provider,
fault lifecycle + dedup, persistence across restarts, runtime API,
snapshot redaction, sim parity and Studio endpoints.
"""
import time

import pytest

from shared import diagnostics_contract as DC
from shared import constants as C
from shared.schemas import ok
from runtime.health.engine import DiagError, HealthEngine
from runtime.health.store import HealthStore
from runtime.health.providers.esp32 import (Esp32Provider,
                                            SimEsp32Client)
from tests.test_esp32 import _esp32  # noqa: F401  (shared helper style)

AUTH = {"Authorization": "Bearer test-token"}


# ---------------------------------------------------------------- contract

def test_contract_validation():
    rec = DC.subsystem_health(
        DC.subsystem_descriptor("esp32:x", "esp32_controller", "FX"),
        DC.HEALTH_HEALTHY, DC.INTEGRATION_COMMISSIONED)
    assert DC.validate_subsystem_health(rec) == []
    bad = dict(rec, health="fine", data_source="maybe")
    errs = DC.validate_subsystem_health(bad)
    assert any("health" in e for e in errs)
    assert any("data_source" in e for e in errs)


def test_health_rollup_ordering():
    assert DC.HEALTH_SEVERITY_ORDER.index(DC.HEALTH_FAULTED) < \
        DC.HEALTH_SEVERITY_ORDER.index(DC.HEALTH_HEALTHY)


# ---------------------------------------------------------------- engine

def _engine(tmp_path, **cfg):
    clock = [1000.0]
    eng = HealthEngine(
        store=HealthStore(tmp_path / "h.db"), now=lambda: clock[0],
        auto_thread=False,
        config={"confirm_collections": 2, "stale_after_s": 30, **cfg})
    return eng, clock


def test_collect_success(tmp_path):
    eng, _ = _engine(tmp_path)
    p = Esp32Provider(SimEsp32Client(), device_id="e1")
    eng.register(p)
    ov = eng.collect_now()
    assert ov["overall_health"] == DC.HEALTH_HEALTHY
    rec = eng.record("esp32:e1")
    assert rec["health"] == DC.HEALTH_HEALTHY
    assert rec["metrics"]["wifi_rssi_dbm"]["value"] == -42
    assert rec["metrics"]["wifi_rssi_dbm"]["unit"] == "dBm"
    assert rec["connectivity"]["reachable"] is True
    evs = eng.events(limit=10)
    assert any(e["event_type"] == "device_connected" for e in evs)


def test_disconnect_then_offline_then_fault(tmp_path):
    eng, clock = _engine(tmp_path)
    cli = SimEsp32Client()
    p = Esp32Provider(cli, device_id="e1")
    eng.register(p)
    eng.collect_now()
    cli.set_offline(True)
    clock[0] += 10
    eng.collect_now()                        # failure 1 -> DEGRADED
    assert eng.record("esp32:e1")["health"] == DC.HEALTH_DEGRADED
    clock[0] += 10
    eng.collect_now()                        # failure 2 -> OFFLINE+fault
    rec = eng.record("esp32:e1")
    assert rec["health"] == DC.HEALTH_OFFLINE
    assert rec["telemetry_stale"] is False    # not yet stale
    assert all(m["stale"] for m in rec["metrics"].values())
    conn = rec["connectivity"]
    assert conn["consecutive_failures"] == 2
    assert conn["connection_losses"] == 1
    faults = eng.faults()
    assert any(f["code"] == "device_unreachable" for f in faults)


def test_recovery_and_fault_lifecycle(tmp_path):
    eng, clock = _engine(tmp_path)
    cli = SimEsp32Client()
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    cli.set_offline(True)
    for _ in range(3):
        clock[0] += 10
        eng.collect_now()
    cli.set_offline(False)
    clock[0] += 10
    eng.collect_now()
    rec = eng.record("esp32:e1")
    assert rec["health"] == DC.HEALTH_HEALTHY
    assert rec["connectivity"]["recoveries"] == 1
    f = eng.store.fault("esp32:e1:device_unreachable")
    assert f["lifecycle"] == "recovered"
    assert f["recovered_at"]
    evs = [e["event_type"] for e in eng.events(limit=50)]
    assert "device_recovered" in evs


def test_fault_dedup_no_event_spam(tmp_path):
    eng, clock = _engine(tmp_path)
    cli = SimEsp32Client()
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    cli.set_offline(True)
    for _ in range(6):
        clock[0] += 10
        eng.collect_now()
    disc = [e for e in eng.events(limit=50)
            if e["event_type"] in ("device_disconnected",
                                   "communication_timeout")]
    assert len(disc) <= 2                     # one transition event max
    f = eng.store.fault("esp32:e1:device_unreachable")
    assert f["occurrences"] >= 1              # upserted, not duplicated


def test_controller_restart_detected(tmp_path):
    eng, clock = _engine(tmp_path)
    cli = SimEsp32Client()
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    clock[0] += 60
    eng.collect_now()                        # uptime ~60s
    cli.restart()
    clock[0] += 10
    eng.collect_now()                        # uptime regresses
    evs = [e for e in eng.events(limit=50)
           if e["event_type"] == "controller_restart"]
    assert evs


def test_firmware_incompatible(tmp_path):
    cli = SimEsp32Client()
    cli.identity = lambda: ok({"device_id": "x", "firmware": "fw/9",
                               "api_version": "9.9", "simulated": True})
    eng, _ = _engine(tmp_path)
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    rec = eng.record("esp32:e1")
    assert rec["health"] == DC.HEALTH_DEGRADED
    assert rec["integration_status"] == DC.INTEGRATION_INCOMPATIBLE
    assert any(f["code"] == "firmware_incompatible" for f in eng.faults())


def test_old_firmware_sensors_unsupported(tmp_path):
    class OldFw(SimEsp32Client):
        def sensors(self):
            raise DiagError("endpoint unsupported", "unsupported")
    eng, _ = _engine(tmp_path)
    eng.register(Esp32Provider(OldFw(), device_id="e1"))
    eng.collect_now()
    rec = eng.record("esp32:e1")
    assert rec["health"] == DC.HEALTH_HEALTHY   # missing endpoint ≠ fault
    assert "sensors" not in rec["capabilities"]
    assert rec["detail"]["sensors_supported"] is False


def test_invalid_sensor_fault(tmp_path):
    cli = SimEsp32Client()
    cli.sensors = lambda: ok({"sensors": [
        {"id": "pir1", "type": "pir", "configured": True,
         "commissioned": True, "valid": False}], "simulated": True})
    eng, _ = _engine(tmp_path)
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    assert any(f["code"] == "invalid_sensor_reading"
               for f in eng.faults())


def test_multi_esp32(tmp_path):
    eng, _ = _engine(tmp_path)
    eng.register(Esp32Provider(SimEsp32Client(), device_id="e1"))
    eng.register(Esp32Provider(SimEsp32Client(), device_id="e2"))
    eng.collect_now()
    assert eng.record("esp32:e1") and eng.record("esp32:e2")


def test_stale_marking(tmp_path):
    eng, clock = _engine(tmp_path)
    eng.register(Esp32Provider(SimEsp32Client(), device_id="e1"))
    eng.collect_now()
    clock[0] += 120                          # beyond stale_after_s
    eng._providers["esp32:e1"].client.set_offline(True)
    eng.collect_now()
    clock[0] += 120
    rec = eng.record("esp32:e1")
    assert rec["telemetry_stale"] is True


def test_metrics_history(tmp_path):
    eng, clock = _engine(tmp_path)
    eng.register(Esp32Provider(SimEsp32Client(), device_id="e1"))
    for _ in range(3):
        eng.collect_now()
        clock[0] += 10
    pts = eng.metrics("esp32:e1", "wifi_rssi_dbm")
    assert len(pts) == 3
    assert all(p["unit"] == "dBm" for p in pts)
    lat = eng.metrics("esp32:e1", "latency_ms")
    assert lat                                 # engine records latency


def test_persistence_across_restart(tmp_path):
    eng, clock = _engine(tmp_path)
    cli = SimEsp32Client()
    eng.register(Esp32Provider(cli, device_id="e1"))
    eng.collect_now()
    cli.set_offline(True)
    for _ in range(3):
        clock[0] += 10
        eng.collect_now()
    eng.store.close()
    # "restart": new engine + new store object on the same file
    eng2, _ = _engine(tmp_path)
    assert any(f["code"] == "device_unreachable"
               for f in eng2.store.faults())
    assert eng2.events(limit=10)


def test_snapshot_and_redaction(tmp_path):
    eng, _ = _engine(tmp_path)
    eng.register(Esp32Provider(SimEsp32Client(), device_id="e1"))
    eng.collect_now()
    snap = eng.snapshot(runtime_info={
        "api_token": "SECRET-TOKEN",
        "config": {"password": "hunter2", "port": 8080}})
    blob = str(snap)
    assert "SECRET-TOKEN" not in blob
    assert "hunter2" not in blob
    assert "<redacted>" in blob
    assert snap["subsystems"][0]["subsystem_id"] == "esp32:e1"


# ---------------------------------------------------------------- runtime API

def test_api_requires_auth(runtime_client):
    r = runtime_client.get("/api/v1/health/system")
    assert r.status_code == 401


def test_api_system(runtime_client):
    r = runtime_client.get("/api/v1/health/system", headers=AUTH)
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["overall_health"] in DC.HEALTH_CLASSES
    ids = {s["subsystem_id"] for s in d["subsystems"]}
    assert "runtime_host" in ids and "esp32:sim-esp32" in ids


def test_api_subsystem_and_events(runtime_client):
    r = runtime_client.get("/api/v1/health/subsystems/esp32:sim-esp32",
                           headers=AUTH)
    assert r.status_code == 200
    rec = r.get_json()["data"]["subsystem"]
    assert DC.validate_subsystem_health(rec) == []
    r = runtime_client.get("/api/v1/health/events?limit=20", headers=AUTH)
    assert r.status_code == 200
    r = runtime_client.get("/api/v1/health/faults", headers=AUTH)
    assert r.status_code == 200
    r = runtime_client.get(
        "/api/v1/health/metrics/esp32:sim-esp32/wifi_rssi_dbm",
        headers=AUTH)
    assert r.status_code == 200
    assert r.get_json()["data"]["points"]


def test_api_unknown_subsystem_404(runtime_client):
    r = runtime_client.get("/api/v1/health/subsystems/nope", headers=AUTH)
    assert r.status_code == 404


def test_api_snapshot(runtime_client):
    r = runtime_client.get("/api/v1/health/snapshot", headers=AUTH)
    assert r.status_code == 200
    snap = r.get_json()["data"]
    assert snap["contract_version"] == DC.DIAGNOSTIC_CONTRACT_VERSION
    blob = str(snap)
    assert "test-token" not in blob          # redaction end-to-end


# ---------------------------------------------------------------- studio

def test_studio_pages(client):
    for p in ("/health/", "/health/events",
              "/health/esp32/esp32:sim-esp32"):
        assert client.get(p).status_code == 200


def test_studio_api_system(client):
    r = client.get("/health/api/system")
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["overall_health"] in DC.HEALTH_CLASSES
    assert d["device"]["mode"] == "simulated"


def test_studio_api_subsystem(client):
    r = client.get("/health/api/subsystems/esp32:sim-esp32")
    assert r.status_code == 200
    rec = r.get_json()["data"]["subsystem"]
    assert rec["data_source"] == "simulated"
    assert rec["detail"]["sensors"]


def test_studio_events_and_faults(client):
    assert client.get("/health/api/events").status_code == 200
    assert client.get("/health/api/faults").status_code == 200
    r = client.get("/health/api/metrics/esp32:sim-esp32/wifi_rssi_dbm")
    assert r.status_code == 200


def test_studio_snapshot_download(client):
    r = client.get("/health/snapshot")
    assert r.status_code == 200
    assert "attachment" in r.headers["Content-Disposition"]
    import json
    snap = json.loads(r.get_data())
    assert snap["subsystems"]


def test_studio_nav_link(client):
    html = client.get("/health/").get_data(as_text=True)
    assert "System Health" in html
    assert "MERLIN" in html
