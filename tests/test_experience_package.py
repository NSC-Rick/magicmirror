"""Experience Package import/export — schema validation, conflict
handling, unresolved-dependency gating and round-trip fidelity."""

import io
import json

import pytest

from shared.experience_package import (analyze_package, build_package,
                                       parse_package, PACKAGE_VERSION)


MIN_DEF = {
    "entry_scene": "s1",
    "activation": {"auto": False},
    "capabilities_required": ["media"],
    "scenes": [
        {"id": "s1", "stage": "anticipation",
         "completion": "all_cues_done", "next": "s2",
         "cues": [{"id": "c1", "type": "media.black"}]},
        {"id": "s2", "stage": "recovery", "completion": "all_cues_done",
         "cues": [{"id": "c2", "type": "lighting.off"}]},
    ],
}


def _pkg(name="Pkg Exp", defn=None, **exp_kw):
    exp = {"name": name, "kind": "directed"}
    exp.update(exp_kw)
    return {"package": "magicmirror/experience-package",
            "package_version": PACKAGE_VERSION,
            "experience": exp,
            "definition": defn or MIN_DEF}


def _import(client, pkg):
    return client.post("/experiences/api/package/import",
                       data={"file": (io.BytesIO(
                           json.dumps(pkg).encode()), "pkg.json")},
                       content_type="multipart/form-data")


def _mk_exp(client, name="target", kind="directed", defn=None):
    r = client.post("/experiences/api", json={"name": name, "kind": kind})
    eid = r.get_json()["data"]["experience"]["id"]
    if kind == "directed" and defn is not False:
        client.put(f"/experiences/api/{eid}/definition",
                   json={"definition": defn or MIN_DEF})
    return eid


# ---------------------------------------------------------------------------
# schema + analysis (unit)
# ---------------------------------------------------------------------------

def test_parse_rejects_bad_json():
    pkg, e = parse_package("{nope")
    assert pkg is None and "invalid JSON" in e


def test_schema_marker_and_version():
    r = analyze_package({"package": "wrong"}, resolve={})
    assert any("package" in e for e in r["errors"])
    r = analyze_package(_pkg(**{"x": 1}), resolve={})
    assert not r["errors"]
    bad = _pkg()
    bad["package_version"] = "2.0.0"
    r = analyze_package(bad, resolve={})
    assert any("incompatible" in e for e in r["errors"])


def test_choreography_errors_surface():
    bad = _pkg(defn={"entry_scene": "ghost",
                     "scenes": [{"id": "s1", "cues": [
                         {"id": "x", "type": "bogus.nope"}]}]})
    r = analyze_package(bad, resolve={})
    assert r["errors"]
    assert r["definition"] is None


def test_asset_resolution_and_missing():
    defn = {"entry_scene": "s1", "scenes": [
        {"id": "s1", "completion": "all_cues_done",
         "cues": [
             {"id": "p", "type": "media.play",
              "params": {"asset_id": "exists"}},
             {"id": "a", "type": "audio.play",
              "params": {"clip": "missing-clip"}},
         ]}]}
    pkg = _pkg(defn=defn)
    pkg["assets"] = [{"asset_id": "exists", "name": "Exists"},
                     {"name": "missing-clip", "kind": "clip_name"}]
    r = analyze_package(pkg, resolve={
        "asset": lambda aid: {"asset_id": aid} if aid == "exists" else None,
        "asset_by_name": lambda n: None})
    assert not r["errors"]
    assert "clip:missing-clip" in r["unresolved"]["assets"]
    assert r["resolutions"]["exists"] == "exists"


def test_name_based_rewrite():
    """Package asset_id resolved by manifest name to a local id."""
    defn = {"entry_scene": "s1", "scenes": [
        {"id": "s1", "completion": "all_cues_done",
         "cues": [{"id": "p", "type": "media.play",
                   "params": {"asset_id": "remote-id"}}]}]}
    pkg = _pkg(defn=defn)
    pkg["assets"] = [{"asset_id": "remote-id", "name": "Local Clip"}]
    r = analyze_package(pkg, resolve={
        "asset": lambda aid: None,
        "asset_by_name": lambda n: {"asset_id": "local-id"}
        if n == "Local Clip" else None})
    assert r["resolutions"]["remote-id"] == "local-id"
    assert r["definition"]["scenes"][0]["cues"][0]["params"][
        "asset_id"] == "local-id"


# ---------------------------------------------------------------------------
# HTTP import flow
# ---------------------------------------------------------------------------

def test_import_preview_writes_nothing(client):
    before = client.get("/experiences/api").get_json()["data"][
        "experiences"]
    r = _import(client, _pkg())
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["token"] and d["summary"]["scenes"] == 2
    after = client.get("/experiences/api").get_json()["data"][
        "experiences"]
    assert len(after) == len(before)          # staged only


def test_import_confirm_new_creates_draft(client):
    r = _import(client, _pkg(name="Fresh Import"))
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "new"})
    assert r.status_code == 201
    exp = r.get_json()["data"]["experience"]
    assert exp["status"] == "draft" and exp["kind"] == "directed"
    d = client.get(f"/experiences/api/{exp['id']}/definition").get_json()
    assert d["data"]["definition"]["scenes"][0]["id"] == "s1"


def test_import_invalid_package_rejected(client):
    r = _import(client, {"not": "a package"})
    assert r.status_code == 400
    assert "package" in r.get_json()["error"]["message"]


def test_import_cancel_writes_nothing(client):
    r = _import(client, _pkg(name="Cancelled"))
    tok = r.get_json()["data"]["token"]
    client.post("/experiences/api/package/import/confirm",
                json={"token": tok, "mode": "cancel"})
    names = [e["name"] for e in client.get("/experiences/api")
             .get_json()["data"]["experiences"]]
    assert "Cancelled" not in names


def test_import_expired_token(client):
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": "ghost", "mode": "new"})
    assert r.status_code == 404


def test_conflict_detection_and_modes(client):
    eid = _mk_exp(client, name="Same Name")
    pkg = _pkg(name="Same Name")
    pkg["experience"]["id"] = eid          # force id conflict too
    r = _import(client, pkg)
    d = r.get_json()["data"]
    assert d["conflicts"].get("id") or d["conflicts"].get("name")

    # revision replaces the existing DRAFT definition
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": d["token"], "mode": "revision"})
    assert r.status_code == 201
    exp = r.get_json()["data"]["experience"]
    assert exp["id"] == eid and exp["status"] == "draft"

    # 'new' creates a second experience with the same name
    r = _import(client, pkg)
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "new"})
    assert r.status_code == 201
    assert r.get_json()["data"]["experience"]["id"] != eid


def test_revision_refuses_published_target(client):
    eid = _mk_exp(client, name="Pub Target")
    r = client.post(f"/experiences/api/{eid}/publish", json={})
    assert r.status_code == 200
    pkg = _pkg(name="Pub Target")
    pkg["experience"]["id"] = eid
    r = _import(client, pkg)
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "revision"})
    assert r.status_code == 409
    # published definition untouched
    d = client.get(f"/experiences/api/{eid}/definition").get_json()
    assert d["data"]["version"] == 1


def test_unresolved_deps_flag_draft_and_block_publish(client):
    defn = {"entry_scene": "s1", "scenes": [
        {"id": "s1", "completion": "all_cues_done",
         "cues": [{"id": "p", "type": "media.play",
                   "params": {"asset_id": "missing-video"}}]}]}
    pkg = _pkg(name="Missing Deps", defn=defn)
    pkg["assets"] = [{"asset_id": "missing-video", "name": "Missing"}]
    r = _import(client, pkg)
    d = r.get_json()["data"]
    assert "missing-video (Missing)" in d["unresolved"]["assets"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": d["token"], "mode": "new"})
    eid = r.get_json()["data"]["experience"]["id"]
    # draft carries the marker; publish is blocked
    dr = client.get(f"/experiences/api/{eid}/definition").get_json()
    assert dr["data"]["definition"].get("_import_unresolved")
    r = client.post(f"/experiences/api/{eid}/publish", json={})
    assert r.status_code == 400
    assert "unresolved" in r.get_json()["error"]["message"]


def test_unsupported_capability_flagged(client):
    defn = dict(MIN_DEF)
    defn["capabilities_required"] = ["media", "teleport"]
    pkg = _pkg(defn=defn)
    pkg["requirements"] = {"capabilities_required": ["media", "teleport"]}
    r = _import(client, pkg)
    assert "teleport" in r.get_json()["data"]["unresolved"][
        "capabilities"]


# ---------------------------------------------------------------------------
# export + round-trip
# ---------------------------------------------------------------------------

def test_export_roundtrip(client, db):
    from studio.models import MediaAsset
    with client.application.app_context():
        db.session.add(MediaAsset(
            id="vid-1", name="Clip One", original_filename="c.mp4",
            asset_type="video"))
        db.session.commit()
    defn = {"entry_scene": "s1",
            "scenes": [{"id": "s1", "completion": "all_cues_done",
                        "cues": [
                            {"id": "c1", "type": "media.black"},
                            {"id": "p", "type": "media.play",
                             "params": {"asset_id": "vid-1"}}]}]}
    eid = _mk_exp(client, name="Round Trip", defn=defn)

    r = client.get(f"/experiences/api/{eid}/export")
    assert r.status_code == 200
    pkg = json.loads(r.get_data(as_text=True))
    assert pkg["package"] == "magicmirror/experience-package"
    assert pkg["experience"]["name"] == "Round Trip"
    assert {a.get("asset_id") for a in pkg["assets"]
            if a.get("asset_id")} == {"vid-1"}
    # no machine-specific leakage
    assert "storage" not in json.dumps(pkg).lower()

    # reimport — same registry so vid-1 resolves; semantics preserved
    r = _import(client, pkg)
    d = r.get_json()["data"]
    assert not d["unresolved"]["assets"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": d["token"], "mode": "new"})
    new_id = r.get_json()["data"]["experience"]["id"]
    got = client.get(f"/experiences/api/{new_id}/definition").get_json()
    gdef = got["data"]["definition"]
    assert gdef["scenes"][0]["cues"] == defn["scenes"][0]["cues"]
    assert gdef["entry_scene"] == defn["entry_scene"]


def test_imported_draft_is_editable(client):
    r = _import(client, _pkg(name="Editable"))
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "new"})
    eid = r.get_json()["data"]["experience"]["id"]
    r = client.put(f"/experiences/api/{eid}/definition",
                   json={"definition": MIN_DEF})
    assert r.status_code == 200


def test_schema_and_guide_endpoints(client):
    r = client.get("/experiences/api/package/schema")
    assert r.status_code == 200
    assert r.get_json()["title"] == "Magic Mirror Experience Package"
    r = client.get("/experiences/api/package/guide")
    assert r.status_code == 200
    assert b"Authoring Guide" in r.data


def test_example_packages_validate():
    """The shipped examples must pass the real analyzer."""
    for f in ("docs/examples/minimal-package.json",
              "docs/examples/onp-001-nice-list-check.json"):
        with open(f) as fh:
            r = analyze_package(json.load(fh), resolve={})
        assert not r["errors"], f"{f}: {r['errors']}"
