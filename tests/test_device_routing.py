"""v0.6.1 hotfix — Runtime device routing + dependency declarations.

Defect 1: default_device() picked the alphabetically-first LIVE device
of ANY type — media transfers could be routed to an ESP32 controller.
Defect 2: `requests` (imported by the ESP32 health provider) was not
declared in runtime/requirements.txt — fresh Pi installs failed at
startup.
"""
import ast
import importlib
import sys
from pathlib import Path

import pytest

from studio.extensions import db
from studio.models import Device, MediaAsset
from studio.services.adapter import (
    default_device, resolve_runtime_device)

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------- routing

def _esp32(name="AAA Lights", mode="live"):
    """Alphabetically-first live ESP32 — the regression fixture."""
    d = Device(name=name, mode=mode, host="10.0.0.50", port=80,
               device_type="esp32")
    db.session.add(d)
    db.session.commit()
    return d


def _runtime(name="Bench Mirror", mode="live"):
    d = Device(name=name, mode=mode, host="10.0.0.60", port=8080,
               device_type="runtime")
    db.session.add(d)
    db.session.commit()
    return d


def _asset():
    a = MediaAsset(name="clip", asset_type="video", enabled=True,
                   sync_state="local")
    db.session.add(a)
    db.session.commit()
    return a


def test_default_device_skips_alphabetically_first_esp32(db):
    _esp32(name="AAA Lights", mode="live")   # sorts before everything
    d = default_device()
    assert d is not None
    assert (d.device_type or "runtime") == "runtime"


def test_default_device_prefers_live_runtime(db):
    _esp32()
    live = _runtime(name="Bench Mirror")
    assert default_device().id == live.id


def test_default_device_simulated_fallback(db):
    _esp32(mode="live")                      # no live runtime at all
    d = default_device()
    assert d is not None
    assert d.mode == "simulated"
    assert (d.device_type or "runtime") == "runtime"


def test_resolve_rejects_explicit_esp32(db):
    e = _esp32()
    device, sel_err = resolve_runtime_device(e.id)
    assert device is None
    code, msg = sel_err
    assert code == "unsupported_device"
    assert e.name in msg


def test_resolve_unknown_id_not_found(db):
    device, sel_err = resolve_runtime_device("nope")
    assert device is None and sel_err[0] == "not_found"


def test_transfer_rejects_esp32_target(client, db):
    e = _esp32()
    a = _asset()
    r = client.post(f"/media/api/{a.id}/transfer",
                    json={"device_id": e.id})
    assert r.status_code == 422
    assert "controller" in r.get_json()["error"]["message"]


def test_play_rejects_esp32_target(client, db):
    e = _esp32()
    a = _asset()
    r = client.post(f"/media/api/{a.id}/play",
                    json={"device_id": e.id})
    assert r.status_code == 422


def test_transfer_names_device_on_success(client, db):
    """Sim runtime is the default → success message names the device."""
    e = _esp32()                     # live ESP32 must NOT win the default
    a = _asset()
    import tempfile, os
    from studio.services.storage import get_storage
    p = get_storage().path_for(a.storage_path or "x.mp4")
    a.storage_path = os.path.basename(p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(b"fake")
    db.session.commit()
    r = client.post(f"/media/api/{a.id}/transfer", json={})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()["data"]
    assert d["device"]["name"]
    assert (d["device"]["id"] != e.id)


def test_control_rejects_esp32_target(client, db):
    e = _esp32()
    r = client.post("/api/control/awaken", json={"device_id": e.id})
    assert r.status_code == 422


def test_experience_deploy_rejects_esp32(client, db):
    e = _esp32()
    r = client.post("/experiences/api", json={"name": "x",
                                            "kind": "directed"})
    eid = r.get_json()["data"]["experience"]["id"]
    r = client.post(f"/experiences/api/{eid}/deploy",
                    json={"device_id": e.id})
    assert r.status_code == 422


def test_esp32_routes_unaffected(client, db):
    """ESP32-specific operations still target ESP32 devices."""
    e = _esp32()
    r = client.get(f"/esp32/api/{e.id}/status")
    assert r.status_code in (200, 502, 504)  # unreachable/timeout = routed
    if r.status_code != 200:
        assert r.get_json()["error"]["code"] in ("unreachable", "timeout",
                                                 "device_error",
                                                 "bad_response")


# ------------------------------------------------------- dependencies

def _declared():
    names = []
    for line in (ROOT / "runtime/requirements.txt").read_text(
            encoding="utf8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            names.append(line.split("==")[0].split(">=")[0].lower())
    return set(names)


def test_requests_declared():
    """Regression for the Pi 5 install failure — provider imports it."""
    assert "requests" in _declared()


def test_third_party_imports_declared():
    """Every top-level third-party import in runtime/ must be declared.

    This is the clean-environment guard: a fresh venv installing only
    requirements.txt must satisfy every import the runtime performs."""
    declared = _declared() | {"python-vlc", "vosk"}  # optional backends
    import_to_dist = {"flask": "flask", "yaml": "pyyaml",
                      "psutil": "psutil", "requests": "requests",
                      "vlc": "python-vlc", "vosk": "vosk",
                      "numpy": "numpy"}
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    # stdlib names removed in 3.13 (audioop) stay import-guarded in
    # code — they are optional fallbacks, never a hard requirement.
    stdlib |= {"audioop"}
    missing = set()
    for py in (ROOT / "runtime").rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf8"))
        for node in ast.walk(tree):
            tops = []
            if isinstance(node, ast.Import):
                tops = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 \
                    and node.module:
                tops = [node.module.split(".")[0]]
            for top in tops:
                if top in stdlib or top in ("runtime", "shared"):
                    continue
                dist = import_to_dist.get(top)
                if dist is None:
                    missing.add(f"{py.name}: undeclared import '{top}'")
                elif dist not in declared:
                    missing.add(f"{py.name}: '{top}' needs '{dist}'")
    assert not missing, missing


def test_esp32_health_provider_imports():
    m = importlib.import_module("runtime.health.providers.esp32")
    assert hasattr(m, "Esp32Provider")


def test_runtime_app_starts(runtime_client):
    """Boot smoke — the path that failed on the fresh Pi install."""
    r = runtime_client.get("/api/v1/health",
                           headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 200
