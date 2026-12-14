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
              "docs/examples/onp-001-nice-list-check.json",
              "docs/examples/r0073-replacement-fixture.json",
              "docs/examples/magical-awakening-calibration.json"):
        with open(f) as fh:
            r = analyze_package(json.load(fh), resolve={})
        assert not r["errors"], f"{f}: {r['errors']}"


# ---------------------------------------------------------------------------
# scene reference integrity — canonical ids vs display names (v0.7.3)
# ---------------------------------------------------------------------------

def _name_ref_defn():
    """Package where transition refs use display names/case variants
    instead of canonical ids — the ChatGPT-authoring failure mode."""
    return {
        "entry_scene": "Anticipation",          # name, not id
        "scenes": [
            {"id": "anticipation", "name": "Anticipation",
             "stage": "anticipation", "completion": "all_cues_done",
             "next": "Manifestation",
             "transitions": [{"to_scene": "Manifestation"}],
             "timeout_s": 30,
             "timeout_behavior": "scene:Manifestation",
             "cues": [
                 {"id": "a_advance", "type": "control.transition",
                  "params": {"to_scene": "Manifestation"}},
                 {"id": "a_branch", "type": "control.branch",
                  "params": {"condition": {"field": "interaction_result",
                                           "op": "eq",
                                           "value": "response_complete"},
                             "then": {"to_scene": "Manifestation"},
                             "else": {"to_scene": "anticipation"}},
                  },
                 {"id": "a_rand", "type": "control.random",
                  "params": {"options": ["Manifestation",
                                         "MANIFESTATION"]}},
             ]},
            {"id": "manifestation", "name": "Manifestation",
             "stage": "manifestation", "completion": "all_cues_done",
             "cues": [{"id": "m1", "type": "media.black"}]},
        ],
    }


def test_display_name_refs_canonicalized():
    """Every ref surface resolves 'Manifestation' → 'manifestation'."""
    r = analyze_package(_pkg(defn=_name_ref_defn()), resolve={})
    assert not r["errors"], r["errors"]
    d = r["definition"]
    s = d["scenes"][0]
    assert d["entry_scene"] == "anticipation"
    assert s["next"] == "manifestation"
    assert s["transitions"][0]["to_scene"] == "manifestation"
    assert s["timeout_behavior"] == "scene:manifestation"
    cues = {c["id"]: c for c in s["cues"]}
    assert cues["a_advance"]["params"]["to_scene"] == "manifestation"
    assert cues["a_branch"]["params"]["then"]["to_scene"] == \
        "manifestation"
    assert cues["a_branch"]["params"]["else"]["to_scene"] == \
        "anticipation"
    assert cues["a_rand"]["params"]["options"] == \
        ["manifestation", "manifestation"]
    assert any("resolved to 'manifestation'" in w
               for w in r["warnings"])


def test_ambiguous_name_ref_rejected():
    defn = {"entry_scene": "a",
            "scenes": [
                {"id": "a", "name": "Twin", "completion": "all_cues_done",
                 "next": "Twin",
                 "cues": [{"id": "x", "type": "media.black"}]},
                {"id": "b", "name": "Twin", "completion": "all_cues_done",
                 "cues": [{"id": "y", "type": "media.black"}]}]}
    r = analyze_package(_pkg(defn=defn), resolve={})
    assert any("ambiguous" in e for e in r["errors"])
    assert r["definition"] is None


def test_unresolved_ref_still_rejected_actionably():
    defn = {"entry_scene": "a",
            "scenes": [{"id": "a", "completion": "all_cues_done",
                        "next": "Nowhere",
                        "cues": [{"id": "x", "type": "media.black"}]}]}
    r = analyze_package(_pkg(defn=defn), resolve={})
    assert any("missing scene 'Nowhere'" in e for e in r["errors"])
    assert r["definition"] is None


def test_import_stores_canonical_ids(client):
    """End-to-end: name-ref package imports clean; stored defn is
    canonical and validates in the Designer."""
    r = _import(client, _pkg(name="Name Refs", defn=_name_ref_defn()))
    assert r.status_code == 200, r.get_json()
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "new"})
    assert r.status_code == 201
    eid = r.get_json()["data"]["experience"]["id"]
    d = client.get(f"/experiences/api/{eid}/definition").get_json()
    assert d["data"]["definition"]["scenes"][0]["next"] == \
        "manifestation"
    # Designer validation is clean post-import
    v = client.get(f"/experiences/api/{eid}/validate").get_json()
    assert not v["data"]["errors"], v["data"]["errors"]


def _put_raw_def(client, eid, defn):
    """Write a definition directly to the model — bypasses PUT
    canonicalization, simulating legacy-persisted broken refs."""
    from studio.extensions import db as _db
    from studio.models import Experience
    with client.application.app_context():
        exp = _db.session.get(Experience, eid)
        exp.definition_dict = defn
        _db.session.commit()


def test_repair_fixes_stored_definition(client):
    """A defn persisted with name refs (pre-canonicalization store) is
    repaired in place."""
    eid = _mk_exp(client, name="Broken Refs", defn=GOOD_DEF)
    _put_raw_def(client, eid, _name_ref_defn())
    # stored verbatim — Designer validation reports the defects
    v = client.get(f"/experiences/api/{eid}/validate").get_json()
    assert any("missing scene 'Manifestation'" in e
               for e in v["data"]["errors"])
    r = client.post(f"/experiences/api/{eid}/repair-scene-refs")
    body = r.get_json()["data"]
    assert r.status_code == 200 and body["changed"]
    assert len(body["rewrites"]) == 8      # every ref surface
    assert not body["ambiguous"] and not body["missing"]
    assert not body["errors"]              # validates clean post-repair
    d = client.get(f"/experiences/api/{eid}/definition").get_json()
    s = d["data"]["definition"]["scenes"][0]
    assert s["next"] == "manifestation"
    assert s["timeout_behavior"] == "scene:manifestation"


def test_repair_non_destructive_on_unresolvable(client):
    defn = {"entry_scene": "a",
            "scenes": [{"id": "a", "name": "A",
                        "completion": "all_cues_done", "next": "Ghost",
                        "cues": [{"id": "x", "type": "media.black"}]}]}
    eid = _mk_exp(client, name="Still Broken", defn=GOOD_DEF)
    _put_raw_def(client, eid, defn)
    r = client.post(f"/experiences/api/{eid}/repair-scene-refs")
    body = r.get_json()["data"]
    assert r.status_code == 200
    assert not body["changed"]
    assert body["missing"] == [
        {"where": "scene a.next", "ref": "Ghost"}]
    # untouched — the bad ref is still reported, not silently dropped
    d = client.get(f"/experiences/api/{eid}/definition").get_json()
    assert d["data"]["definition"]["scenes"][0]["next"] == "Ghost"


def test_repaired_experience_rehearses(client):
    """Repaired defn passes simulated rehearsal (entry scene real,
    transitions fire)."""
    eid = _mk_exp(client, name="Rehearse Me", defn=GOOD_DEF)
    _put_raw_def(client, eid, _name_ref_defn())
    client.post(f"/experiences/api/{eid}/repair-scene-refs")
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": eid})
    assert r.status_code == 201, r.get_json()
    # entry_scene resolved to canonical id — director entered it
    assert r.get_json()["data"]["started"]["scene_id"] == "anticipation"
    sid = r.get_json()["data"]["session"]
    snap = client.get(f"/experiences/api/rehearse/{sid}/state") \
        .get_json()["data"]["snapshot"]
    assert snap["state"] in ("running", "idle", "completed")


def test_export_reimport_canonical_roundtrip(client):
    """Export → reimport of a canonical defn stays canonical."""
    defn = {"entry_scene": "anticipation", "scenes":
            _name_ref_defn()["scenes"]}
    from shared.experience_package import canonicalize_scene_refs
    canonicalize_scene_refs(defn)
    eid = _mk_exp(client, name="Canonical RT", defn=defn)
    pkg = json.loads(client.get(f"/experiences/api/{eid}/export")
                     .get_data(as_text=True))
    r = _import(client, pkg)
    assert r.status_code == 200
    tok = r.get_json()["data"]["token"]
    r = client.post("/experiences/api/package/import/confirm",
                    json={"token": tok, "mode": "new"})
    new_id = r.get_json()["data"]["experience"]["id"]
    got = client.get(f"/experiences/api/{new_id}/definition").get_json()
    s = got["data"]["definition"]["scenes"][0]
    assert s["next"] == "manifestation"
    assert s["timeout_behavior"] == "scene:manifestation"


# ---------------------------------------------------------------------------
# draft/publish boundary — invalid drafts never reach published or runtime
# ---------------------------------------------------------------------------

GOOD_DEF = {
    "entry_scene": "s1",
    "scenes": [
        {"id": "s1", "stage": "engagement", "completion": "all_cues_done",
         "cues": [{"id": "c1", "type": "media.black"}]},
    ],
}

BROKEN_REF_DEF = {
    "entry_scene": "s1",
    "scenes": [{"id": "s1", "completion": "all_cues_done",
                "next": "Ghost",
                "cues": [{"id": "x", "type": "media.black"}]}],
}


def _publish(client, eid):
    return client.post(f"/experiences/api/{eid}/publish")


def test_definition_put_canonicalizes(client):
    """PUT now resolves unambiguous name refs before storing — the
    vector that persisted 'Manifestation' refs is closed at source."""
    eid = _mk_exp(client, name="PUT canon", defn=False)
    r = client.put(f"/experiences/api/{eid}/definition",
                   json={"definition": _name_ref_defn()})
    body = r.get_json()["data"]
    assert r.status_code == 200
    assert body["canonicalized"], "expected rewrites reported"
    d = client.get(f"/experiences/api/{eid}/definition").get_json()
    s = d["data"]["definition"]["scenes"][0]
    assert s["next"] == "manifestation"
    assert not body["errors"]


def test_broken_draft_never_clobbers_published(client):
    """An invalid draft may persist for authoring, but publish is
    blocked and the last-good published definition is untouched."""
    eid = _mk_exp(client, name="Boundary", defn=GOOD_DEF)
    r = _publish(client, eid)
    assert r.status_code == 200, r.get_json()
    published_before = client.get(
        f"/experiences/api/{eid}/definition").get_json()["data"]
    pub_def = published_before["published"]
    assert pub_def["scenes"][0]["id"] == "s1"

    # corrupt the draft with an unresolvable ref
    client.put(f"/experiences/api/{eid}/definition",
               json={"definition": BROKEN_REF_DEF})
    v = client.get(f"/experiences/api/{eid}/validate").get_json()
    assert any("missing scene 'Ghost'" in e
               for e in v["data"]["errors"])

    # publish refuses; published definition is byte-identical
    r = _publish(client, eid)
    assert r.status_code == 400
    after = client.get(
        f"/experiences/api/{eid}/definition").get_json()["data"]
    assert after["published"] == pub_def
    assert after["definition"]["scenes"][0]["next"] == "Ghost"  # draft kept


def test_directed_deploy_sends_published_not_draft(client):
    """api_deploy for a directed exp pushes the published compiled
    definition — an invalid draft never leaves Studio."""
    eid = _mk_exp(client, name="Deploy Boundary", defn=GOOD_DEF)
    assert _publish(client, eid).status_code == 200
    client.put(f"/experiences/api/{eid}/definition",
               json={"definition": BROKEN_REF_DEF})
    r = client.post(f"/experiences/api/{eid}/deploy")
    assert r.status_code == 200, r.get_json()   # published defn deploys
    # the sim runtime's director holds the *published* defn —
    # it entered _defs (only reachable via validated deploy)
    st = client.get("/experiences/api/monitor").get_json()["data"]
    deployed = st["director"]["deployed"]
    assert eid in deployed


def test_unpublished_directed_deploy_execute_refused(client):
    eid = _mk_exp(client, name="No Publish", defn=GOOD_DEF)
    r = client.post(f"/experiences/api/{eid}/deploy")
    assert r.status_code == 400
    assert "publish first" in r.get_json()["error"]["message"]
    r = client.post(f"/experiences/api/{eid}/execute")
    assert r.status_code == 400
    assert "publish first" in r.get_json()["error"]["message"]


def test_put_canonicalized_draft_publishes(client):
    """PUT-canonicalized drafts are publishable — the whole
    name-ref → canonical-id → publish path closes the loop."""
    eid = _mk_exp(client, name="Canon Publish", defn=False)
    client.put(f"/experiences/api/{eid}/definition",
               json={"definition": _name_ref_defn()})
    r = _publish(client, eid)
    assert r.status_code == 200, r.get_json()
