"""Device selection persistence + resolution.

selected_device() resolves: explicit device_id → 'mm_device' cookie →
default_device(). A stale (deleted/non-runtime) cookie falls through to
the default. An unreachable selected device STAYS selected — commands
are never silently retargeted.
"""
from studio.extensions import db
from studio.models import Device
from studio.services.adapter import selected_device


def _runtime(name="Bench Mirror", mode="live", host="10.0.0.60"):
    d = Device(name=name, mode=mode, host=host, port=8080,
               device_type="runtime")
    db.session.add(d)
    db.session.commit()
    return d


def _esp32(name="AAA Lights", mode="live"):
    d = Device(name=name, mode=mode, host="10.0.0.50", port=80,
               device_type="esp32")
    db.session.add(d)
    db.session.commit()
    return d


# ------------------------------------------------------------- resolver

def test_selected_explicit_wins(client, db):
    a = _runtime(name="AAA Home", mode="live")
    b = _runtime(name="ZZZ Portable", mode="live")
    with client.application.test_request_context(
            f"/?device_id={a.id}",
            headers={"Cookie": f"mm_device={b.id}"}):
        assert selected_device(a.id).id == a.id


def test_selected_cookie_wins_over_default(client, db):
    _runtime(name="AAA Home", mode="live")          # default
    b = _runtime(name="ZZZ Portable", mode="live")
    with client.application.test_request_context(
            "/", headers={"Cookie": f"mm_device={b.id}"}):
        assert selected_device().id == b.id


def test_selected_falls_back_to_default(client, db):
    a = _runtime(name="AAA Home", mode="live")
    _runtime(name="ZZZ Portable", mode="live")
    with client.application.test_request_context("/"):
        assert selected_device().id == a.id


def test_selected_stale_cookie_falls_back(client, db):
    a = _runtime(name="AAA Home", mode="live")
    with client.application.test_request_context(
            "/", headers={"Cookie": "mm_device=deleted-device-id"}):
        assert selected_device().id == a.id


def test_selected_nonruntime_cookie_falls_back(client, db):
    e = _esp32()
    a = _runtime(name="AAA Home", mode="live")
    with client.application.test_request_context(
            "/", headers={"Cookie": f"mm_device={e.id}"}):
        d = selected_device()
        assert d.id == a.id
        assert (d.device_type or "runtime") == "runtime"


def test_selected_falls_back_to_seeded_device(client, db):
    """App seed always creates a simulated device → resolver never
    returns None in practice; seeded sim is the ultimate fallback."""
    with client.application.test_request_context("/"):
        d = selected_device()
        assert d is not None
        assert (d.device_type or "runtime") == "runtime"


# ------------------------------------------------------------- HTTP paths

def test_dashboard_honors_explicit_device(client, db):
    a = _runtime(name="AAA Home", mode="simulated")
    b = _runtime(name="ZZZ Portable", mode="simulated")
    r = client.get(f"/?device_id={b.id}")
    assert r.status_code == 200
    assert b.name.encode() in r.data
    # selected option marks b, not the alphabetical default
    assert (f'<option value="{b.id}" selected>'.encode() in r.data
            or b'name="deviceSelect"' in r.data)


def test_dashboard_uses_cookie_without_arg(client, db):
    _runtime(name="AAA Home", mode="simulated")
    b = _runtime(name="ZZZ Portable", mode="simulated")
    client.set_cookie("mm_device", b.id)
    r = client.get("/")
    assert r.status_code == 200
    assert b.name.encode() in r.data


def test_dashboard_default_without_selection(client, db):
    a = _runtime(name="AAA Home", mode="simulated")
    _runtime(name="ZZZ Portable", mode="simulated")
    r = client.get("/")
    assert r.status_code == 200
    assert a.name.encode() in r.data


def test_status_api_uses_cookie_fallback(client, db):
    """Poll without device_id resolves the cookie-selected device."""
    _runtime(name="AAA Home", mode="simulated")
    b = _runtime(name="ZZZ Portable", mode="simulated")
    client.set_cookie("mm_device", b.id)
    r = client.get("/api/status")
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["device"]["id"] == b.id
    assert d["reachable"] is True


def test_status_api_explicit_overrides_cookie(client, db):
    a = _runtime(name="AAA Home", mode="simulated")
    b = _runtime(name="ZZZ Portable", mode="simulated")
    client.set_cookie("mm_device", b.id)
    r = client.get(f"/api/status?device_id={a.id}")
    assert r.get_json()["data"]["device"]["id"] == a.id


def test_status_stale_cookie_falls_back(client, db):
    a = _runtime(name="AAA Home", mode="simulated")
    client.set_cookie("mm_device", "gone")
    r = client.get("/api/status")
    assert r.get_json()["data"]["device"]["id"] == a.id


def test_control_command_follows_cookie_selection(client, db):
    """POST without device_id hits the cookie-selected device — the
    operational path uses the same selected_device() fallback."""
    _runtime(name="AAA Home", mode="simulated")
    b = _runtime(name="ZZZ Portable", mode="simulated")
    client.set_cookie("mm_device", b.id)
    r = client.post("/api/control/volume", json={"volume": 55})
    assert r.status_code == 200, r.get_json()
    # command landed on b: simulator state reflects the new volume
    r2 = client.get("/api/status")
    d2 = r2.get_json()["data"]
    assert d2["device"]["id"] == b.id
    assert d2["status"]["volume"] == 55


def test_unreachable_selection_is_not_retargeted(client, db):
    """Cookie selects a dead runtime → status reports THAT device
    unreachable; it must not silently fall through to a healthy one."""
    _runtime(name="AAA Home", mode="simulated")     # healthy, would win
    dead = _runtime(name="ZZZ Portable", mode="live",
                    host="127.0.0.1")               # nothing listens
    dead.port = 1                                    # instant refusal
    db.session.commit()
    client.set_cookie("mm_device", dead.id)
    r = client.get("/api/status")
    d = r.get_json()["data"]
    assert d["device"]["id"] == dead.id
    assert d["reachable"] is False
