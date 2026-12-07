"""Media Library asset editing — metadata update, identity preservation,
runtime metadata synchronization (synced/pending/retry), profile
reconciliation, Control Center count refresh, disabled exclusion and
technical-metadata refresh."""
import io
import struct
import uuid
from types import SimpleNamespace as NS

from studio.extensions import db as studio_db
from studio.models import (Device, Experience, ExperienceStep,
                           MediaAsset)
from studio.services import media_inspect
from studio.services.adapter import get_adapter

AUTH = {"Authorization": "Bearer test-token"}


# -- helpers -----------------------------------------------------------------

def _sim_device(client):
    devices = client.get("/devices/api").get_json()["data"]["devices"]
    return [d for d in devices if d["mode"] == "simulated"][0]


def _asset(studio_app, deploy=None, **kw):
    """MediaAsset row; `deploy`=device_id pushes meta into the sim index."""
    with studio_app.app_context():
        kw.setdefault("id", uuid.uuid4().hex)
        kw.setdefault("name", "Clip " + kw["id"][:4])
        kw.setdefault("asset_type", "video")
        kw.setdefault("category", "idle")
        kw.setdefault("character_id", "persophany")
        kw.setdefault("original_filename", "flow_v2.mp4")
        kw.setdefault("checksum_sha256", "deadbeef" + kw["id"][:8])
        kw.setdefault("storage_path", f"fake/{kw['id']}.mp4")
        a = MediaAsset(**kw)
        studio_db.session.add(a)
        studio_db.session.commit()
        if deploy:
            dev = studio_db.session.get(Device, deploy)
            get_adapter(dev)._assets[a.id] = {
                "asset_id": a.id, "name": a.name,
                "category": a.category or "",
                "character_id": a.character_id or "",
                "enabled": bool(a.enabled),
                "loop_eligible": bool(a.loop_eligible),
                "asset_type": a.asset_type,
            }
        return NS(id=a.id)


def _get(client, asset_id):
    return client.get(f"/media/api/{asset_id}").get_json()["data"]["asset"]


def _live_device(studio_app):
    """Unreachable 'live' device — default_device() prefers live mode."""
    with studio_app.app_context():
        d = Device(name="Ghost Mirror", mode="live",
                   host="127.0.0.1", port=1, status="offline")
        studio_db.session.add(d)
        studio_db.session.commit()
        return NS(id=d.id)


def _fake_mp4(path, timescale=1000, duration_units=5000):
    """Minimal MP4: ftyp + a mvhd atom the fallback parser can read."""
    payload = b"\x00" + b"\x00" * 11  # v0 + flags + ctime + mtime
    payload += struct.pack(">I", timescale) + struct.pack(">I", duration_units)
    payload += b"\x00" * 60
    path.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isom"
                     + struct.pack(">I", len(payload) + 8) + b"mvhd" + payload)


# -- editing ------------------------------------------------------------------

def test_edit_all_fields(studio_app, client):
    a = _asset(studio_app)
    r = client.put(f"/media/api/{a.id}", json={
        "name": "Wave Hello v3", "category": "greeting",
        "character_id": "orion", "description": "Flow draft",
        "loop_eligible": False, "enabled": False})
    d = r.get_json()["data"]
    assert r.status_code == 200
    a2 = d["asset"]
    assert a2["name"] == "Wave Hello v3"
    assert a2["category"] == "greeting"
    assert a2["character_id"] == "orion"
    assert a2["description"] == "Flow draft"
    assert a2["loop_eligible"] is False
    assert a2["enabled"] is False


def test_edit_preserves_identity(studio_app, client):
    a = _asset(studio_app)
    with studio_app.app_context():
        before = studio_db.session.get(MediaAsset, a.id)
        identity = (before.id, before.checksum_sha256,
                    before.storage_path, before.original_filename)
    client.put(f"/media/api/{a.id}", json={"name": "Renamed Clip"})
    after = _get(client, a.id)
    assert after["name"] == "Renamed Clip"
    with studio_app.app_context():
        b = studio_db.session.get(MediaAsset, a.id)
        assert (b.id, b.checksum_sha256, b.storage_path,
                b.original_filename) == identity


def test_edit_validation(studio_app, client):
    a = _asset(studio_app)
    r = client.put(f"/media/api/{a.id}", json={"name": "  "})
    assert r.status_code == 400
    r = client.put(f"/media/api/{a.id}", json={"category": "not_a_cat"})
    assert r.status_code == 400
    r = client.put(f"/media/api/{a.id}", json={"character_id": "ghost"})
    assert r.status_code == 400
    assert _get(client, a.id)["category"] == "idle"  # untouched


# -- runtime metadata sync -----------------------------------------------------

def test_sync_on_deployed_asset(studio_app, client):
    dev = _sim_device(client)
    a = _asset(studio_app, deploy=dev["id"])
    r = client.put(f"/media/api/{a.id}",
                   json={"category": "farewell", "name": "Bye Wave"})
    d = r.get_json()["data"]
    assert d["sync"]["state"] == "synced"
    with studio_app.app_context():
        sim_meta = get_adapter(
            studio_db.session.get(Device, dev["id"]))._assets[a.id]
    assert sim_meta["category"] == "farewell"
    assert sim_meta["name"] == "Bye Wave"
    assert _get(client, a.id)["sync_state"] == "synced"


def test_sync_local_when_not_deployed(studio_app, client):
    _sim_device(client)
    a = _asset(studio_app)
    r = client.put(f"/media/api/{a.id}", json={"category": "greeting"})
    d = r.get_json()["data"]
    assert d["sync"]["state"] == "local"
    assert d["sync"]["deployed"] is False


def test_offline_pending_and_retry(studio_app, client):
    dev = _sim_device(client)
    a = _asset(studio_app, deploy=dev["id"])
    ghost = _live_device(studio_app)  # unreachable live device wins default
    r = client.put(f"/media/api/{a.id}", json={"name": "Pending Name"})
    d = r.get_json()["data"]
    assert d["sync"]["state"] == "pending"
    assert _get(client, a.id)["sync_state"] == "pending"
    # retry while still unreachable -> still pending, never false-acked
    r = client.post(f"/media/api/{a.id}/sync")
    assert r.get_json()["data"]["sync"]["state"] == "pending"
    # device removed -> default falls back to the sim where it is deployed
    with studio_app.app_context():
        studio_db.session.delete(studio_db.session.get(Device, ghost.id))
        studio_db.session.commit()
    r = client.post(f"/media/api/{a.id}/sync")
    assert r.get_json()["data"]["sync"]["state"] == "synced"
    with studio_app.app_context():
        sim_meta = get_adapter(
            studio_db.session.get(Device, dev["id"]))._assets[a.id]
    assert sim_meta["name"] == "Pending Name"


# -- selection + counts ---------------------------------------------------------

def test_disabled_excluded_from_category_trigger(studio_app, client):
    dev = _sim_device(client)
    a = _asset(studio_app, deploy=dev["id"])
    client.put(f"/media/api/{a.id}", json={"enabled": False})
    r = client.post("/api/control/category", json={
        "category": "idle", "device_id": dev["id"]})
    assert r.get_json()["ok"] is False  # nothing eligible left


def test_control_center_counts_follow_edits(studio_app, client):
    dev = _sim_device(client)
    a = _asset(studio_app, deploy=dev["id"])
    url = "/api/control/categories?character_id=persophany&device_id=" + dev["id"]
    def _by_id():
        d = client.get(url).get_json()["data"]
        return {c["id"]: c for c in d["categories"]}
    before = _by_id()["idle"]
    client.put(f"/media/api/{a.id}", json={"category": "greeting"})
    after = _by_id()
    assert after["idle"]["associated"] == before["associated"] - 1
    assert after["greeting"]["associated"] >= 1
    assert after["greeting"]["deployed"] >= 1  # meta sync moved it live


def test_reference_warning_on_reassign(studio_app, client):
    a = _asset(studio_app)
    with studio_app.app_context():
        exp = Experience(id=uuid.uuid4().hex, name="E2E Flow")
        studio_db.session.add(exp)
        studio_db.session.flush()
        step = ExperienceStep(id=uuid.uuid4().hex, experience_id=exp.id,
                              order_index=0, action="play")
        step.params_dict = {"asset_id": a.id}
        studio_db.session.add(step)
        studio_db.session.commit()
    r = client.put(f"/media/api/{a.id}", json={"category": "farewell"})
    d = r.get_json()["data"]
    assert d["references"]["experience_steps"] == 1
    assert d["warnings"]


# -- runtime reconcile + endpoint ----------------------------------------------

def test_runtime_profile_reconcile(runtime_ctx):
    ctx = runtime_ctx
    ctx.assets.store(io.BytesIO(b"data"), "a1", "a1.mp4",
                     meta={"category": "idle", "character_id": "persophany"})
    ctx.animations.profiles["persophany"] = {
        "character_id": "persophany",
        "selection": {"idle": "sequential", "farewell": "sequential"},
        "library": {"idle": [{"asset_id": "a1", "weight": 5}],
                    "farewell": []},
    }
    r = ctx.update_asset_meta("a1", {"category": "farewell",
                                     "character_id": "persophany"})
    assert r["reconciled"]
    lib = ctx.animations.profiles["persophany"]["library"]
    assert lib["idle"] == []
    assert lib["farewell"][0]["asset_id"] == "a1"
    assert lib["farewell"][0]["weight"] == 5  # config preserved on move
    # stale category can no longer trigger it
    res = ctx.animations.trigger_category("idle", character_id="persophany")
    assert not res.get("triggered")
    res = ctx.animations.trigger_category("farewell",
                                          character_id="persophany")
    assert res["triggered"] and res["asset_id"] == "a1"


def test_runtime_disabled_excluded(runtime_ctx):
    ctx = runtime_ctx
    ctx.assets.store(io.BytesIO(b"data"), "a1", "a1.mp4",
                     meta={"category": "idle", "character_id": "persophany",
                           "enabled": False})
    res = ctx.animations.trigger_category("idle", character_id="persophany")
    assert not res.get("triggered")


def test_meta_endpoint(runtime_client):
    ctx = runtime_client.application.ctx
    ctx.assets.store(io.BytesIO(b"data"), "a9", "a9.mp4",
                     meta={"category": "idle"})
    r = runtime_client.patch("/api/v1/assets/a9/meta",
                             json={"meta": {"category": "greeting"}},
                             headers=AUTH)
    assert r.status_code == 200
    assert ctx.assets.get("a9")["meta"]["category"] == "greeting"
    r = runtime_client.patch("/api/v1/assets/nope/meta",
                             json={"meta": {}}, headers=AUTH)
    assert r.status_code == 404


# -- technical metadata ---------------------------------------------------------

def test_mp4_duration_fallback(tmp_path):
    f = tmp_path / "clip.mp4"
    _fake_mp4(f, timescale=1000, duration_units=7500)
    assert media_inspect._mp4_duration(f) == 7.5
    other = tmp_path / "clip.bin"
    other.write_bytes(b"mvhd" + b"\x00" * 40)
    assert media_inspect._mp4_duration(other) is None  # wrong extension
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"no atoms here")
    assert media_inspect._mp4_duration(bad) is None


def test_refresh_meta(studio_app, client, tmp_path):
    a = _asset(studio_app)
    with studio_app.app_context():
        from studio.services.storage import get_storage
        from pathlib import Path
        path = Path(get_storage().path_for(
            studio_db.session.get(MediaAsset, a.id).storage_path))
        path.parent.mkdir(parents=True, exist_ok=True)
        _fake_mp4(path, timescale=1000, duration_units=3200)
    r = client.post(f"/media/api/{a.id}/refresh-meta")
    d = r.get_json()["data"]
    assert d["asset"]["duration_sec"] == 3.2


# -- deployed visibility: consistent runtime inventory across Studio ---------

def _upload(client, name="clip.mp4", data=b"fake mp4 bytes"):
    import io
    return client.post("/media/api/upload",
                       data={"file": (io.BytesIO(data), name)},
                       content_type="multipart/form-data")


def test_list_reports_runtime_deployed(studio_app, client):
    """Media Library reads the same runtime index the Control Center
    uses — assets present on the device report deployed=True."""
    dev = _sim_device(client)
    a_on = _asset(studio_app, deploy=dev["id"], id="ondev-0001")
    a_off = _asset(studio_app, id="offdev-001")
    body = client.get("/media/api").get_json()["data"]
    assert body["runtime"]["reachable"] is True
    by_id = {a["id"]: a for a in body["assets"]}
    assert by_id[a_on.id]["deployed"] is True
    assert by_id[a_off.id]["deployed"] is False


def test_list_deployed_unknown_when_runtime_down(studio_app, client):
    """Unreachable runtime → deployed=None + reachable=False — status
    unknown, never a false 'not deployed'."""
    _live_device(studio_app)
    _asset(studio_app, id="unknown-01")
    body = client.get("/media/api").get_json()["data"]
    assert body["runtime"]["reachable"] is False
    for a in body["assets"]:
        assert a["deployed"] is None


def test_transfer_marks_asset_synced(client):
    """File transfer ack is a verified deploy (checksum-verified) — the
    meta-sync flag must reflect it. This was the 1-of-9 badge defect:
    deployed assets stayed sync_state='local' forever."""
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    assert _get(client, aid)["sync_state"] != "synced"
    r = client.post(f"/media/api/{aid}/transfer")
    assert r.status_code == 200
    assert _get(client, aid)["sync_state"] == "synced"
    # and the runtime index now lists it — Media Library shows deployed
    body = client.get("/media/api").get_json()["data"]
    by_id = {a["id"]: a for a in body["assets"]}
    assert by_id[aid]["deployed"] is True
