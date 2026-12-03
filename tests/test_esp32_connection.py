"""v0.5.1 — ESP32 Device Manager connection-test hardening.

Covers the defect where a *successful* connection reported
"Connection failed: can't access property 'compatible', r.data is
undefined" (frontend read r.data on an already-unwrapped response),
plus the full failure matrix: unreachable, timeout, malformed
responses, incompatible firmware, and response-contract stability.
"""
import requests

from studio.services import esp32_client
from studio.services.esp32_client import SimulatedEsp32
from shared import constants as C
from shared.schemas import ok


def _register(client, live=False):
    r = client.post("/esp32/api/register", json={
        "name": "FX-Hotfix", "host": "192.168.1.99" if live else "",
        "port": 80, "api_token": "tok", "simulated": not live})
    assert r.status_code == 201
    return r.get_json()["data"]["device"]["id"]


def _device_row(client, did):
    devs = client.get("/devices/api").get_json()["data"]["devices"]
    return [d for d in devs if d["id"] == did][0]


class _FakeResp:
    def __init__(self, status_code=200, payload=None, bad_json=False):
        self.status_code = status_code
        self._payload = payload
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("no json")
        return self._payload


# -- success path -------------------------------------------------------------

def test_successful_connection_contract(client):
    did = _register(client)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["compatible"] is True
    assert data["api_version"] == C.LIGHTING_API_VERSION
    assert data["firmware"]
    assert data["expected_api_version"] == C.LIGHTING_API_VERSION
    dev = _device_row(client, did)
    assert dev["status"] == "online"
    assert dev["commissioning_status"] == "commissioned"


# -- connectivity failures ----------------------------------------------------

def test_unreachable_device(client, monkeypatch):
    did = _register(client, live=True)

    def boom(*a, **k):
        raise requests.ConnectionError("no route to host")
    monkeypatch.setattr(esp32_client.requests, "request", boom)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 502
    e = r.get_json()["error"]
    assert e["code"] == "unreachable"
    assert "unreachable" in e["message"]
    assert _device_row(client, did)["status"] == "offline"


def test_connection_timeout(client, monkeypatch):
    did = _register(client, live=True)

    def boom(*a, **k):
        raise requests.ConnectTimeout("timed out")
    monkeypatch.setattr(esp32_client.requests, "request", boom)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 504
    e = r.get_json()["error"]
    assert e["code"] == "timeout"
    assert "timed out" in e["message"]
    assert _device_row(client, did)["status"] == "offline"


# -- malformed responses --------------------------------------------------------

def test_non_json_response(client, monkeypatch):
    did = _register(client, live=True)
    monkeypatch.setattr(
        esp32_client.requests, "request",
        lambda *a, **k: _FakeResp(200, bad_json=True))
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 502
    e = r.get_json()["error"]
    assert e["code"] == "bad_response"
    assert "not JSON" in e["message"]


def test_unexpected_payload_shape(client, monkeypatch):
    """Valid JSON but not the ok/err envelope (e.g. wrong device on
    that IP answering HTTP)."""
    did = _register(client, live=True)
    monkeypatch.setattr(
        esp32_client.requests, "request",
        lambda *a, **k: _FakeResp(200, payload={"status": "ok"}))
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 502
    assert r.get_json()["error"]["code"] == "bad_response"


def test_list_payload_not_dict(client, monkeypatch):
    did = _register(client, live=True)
    monkeypatch.setattr(
        esp32_client.requests, "request",
        lambda *a, **k: _FakeResp(200, payload=["not", "a", "dict"]))
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 502
    assert r.get_json()["error"]["code"] == "bad_response"


def test_identity_missing_api_version(client, monkeypatch):
    """Envelope is valid but identity data lacks api_version —
    must report incompatible, not crash."""
    monkeypatch.setattr(
        SimulatedEsp32, "identity",
        lambda self: ok({"device_id": "x", "firmware": "fw/9.9",
                         "simulated": True}))
    did = _register(client)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["compatible"] is False
    assert data["diagnostic"] == "identity missing api_version"
    assert _device_row(client, did)["status"] == "incompatible"


# -- firmware compatibility -----------------------------------------------------

def test_incompatible_firmware_major(client, monkeypatch):
    monkeypatch.setattr(
        SimulatedEsp32, "identity",
        lambda self: ok({"device_id": "x", "firmware": "fw/2.0",
                         "api_version": "2.0", "simulated": True}))
    did = _register(client)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["compatible"] is False
    assert data["expected_api_version"] == C.LIGHTING_API_VERSION
    dev = _device_row(client, did)
    assert dev["status"] == "incompatible"
    assert dev["commissioning_status"] == "incompatible"
    assert dev["api_version"] == "2.0"


def test_backward_compatible_minor_version(client, monkeypatch):
    """Older/newer minor firmware on the same API major stays
    compatible — existing deployed firmware keeps working."""
    monkeypatch.setattr(
        SimulatedEsp32, "identity",
        lambda self: ok({"device_id": "x", "firmware": "fw/1.9",
                         "api_version": "1.9", "simulated": True}))
    did = _register(client)
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.get_json()["data"]["compatible"] is True
    assert _device_row(client, did)["commissioning_status"] == \
        "commissioned"


def test_auth_failure_distinct_code(client, monkeypatch):
    """A device-side rejection keeps its own code/status — not
    collapsed into a generic failure."""
    did = _register(client, live=True)
    monkeypatch.setattr(
        esp32_client.requests, "request",
        lambda *a, **k: _FakeResp(
            401, payload={"ok": False, "error": {
                "code": "unauthorized", "message": "bad token"}}))
    r = client.post(f"/esp32/api/{did}/test-connection")
    assert r.status_code == 400
    e = r.get_json()["error"]
    assert e["code"] == "unauthorized"
    assert "bad token" in e["message"]


# -- proxied surfaces ----------------------------------------------------------

def test_capabilities_proxy_success(client):
    did = _register(client)
    r = client.get(f"/esp32/api/{did}/capabilities")
    assert r.status_code == 200
    caps = r.get_json()["data"]
    assert "chase" in caps["effects"]
    assert caps["simulated"] is True


def test_capabilities_proxy_device_error(client, db):
    from studio.models import Device
    did = _register(client)
    esp32_client.get_esp32(
        db.session.get(Device, did))._fails.add("capabilities")
    r = client.get(f"/esp32/api/{did}/capabilities")
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "simulated_fault"


# -- frontend contract ----------------------------------------------------------

def test_device_list_js_uses_unwrapped_data(client):
    """Regression guard: post()/api() unwrap {ok,data} — the page must
    read r.compatible, never r.data.compatible."""
    r = client.get("/devices/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "r.data.compatible" not in html
    assert "r.compatible === true" in html


def test_unknown_device_404(client):
    r = client.post("/esp32/api/nonexistent/test-connection")
    assert r.status_code == 404
    assert r.get_json()["error"]["code"] == C.ERR_NOT_FOUND
