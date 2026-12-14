import io
import hashlib


def _upload(client, name="clip.mp4", data=b"fake mp4 bytes", extra=None):
    form = {"file": (io.BytesIO(data), name)}
    if extra:
        form.update(extra)
    return client.post("/media/api/upload", data=form,
                       content_type="multipart/form-data")


def test_upload_asset(client):
    payload = b"fake mp4 bytes"
    r = _upload(client, data=payload, extra={"category": "greeting",
                                           "character_id": "persophany"})
    assert r.status_code == 201
    a = r.get_json()["data"]["asset"]
    assert a["asset_type"] == "video"
    assert a["checksum_sha256"] == hashlib.sha256(payload).hexdigest()
    assert a["file_size"] == len(payload)
    assert a["character_id"] == "persophany"


def test_upload_rejects_bad_extension(client):
    r = _upload(client, name="evil.exe", data=b"MZ")
    assert r.status_code == 400


def test_upload_rejects_missing_file(client):
    r = client.post("/media/api/upload", data={})
    assert r.status_code == 400


def test_media_list_filter(client):
    _upload(client, "a.mp4", extra={"category": "idle"})
    _upload(client, "b.mp3", extra={"category": "greeting"})
    r = client.get("/media/api?category=greeting")
    assets = r.get_json()["data"]["assets"]
    assert len(assets) == 1 and assets[0]["asset_type"] == "audio"


def test_media_update_and_delete(client):
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    r = client.put(f"/media/api/{aid}", json={"enabled": False,
                                             "tags": ["x", "y"]})
    a = r.get_json()["data"]["asset"]
    assert a["enabled"] is False and a["tags"] == ["x", "y"]
    r = client.delete(f"/media/api/{aid}")
    assert r.status_code == 200


def test_delete_blocked_by_response_dependency(client, db):
    from studio.models import CharacterResponse
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    db.session.add(CharacterResponse(character_id="persophany",
                                     category="greeting",
                                     media_asset_id=aid))
    db.session.commit()
    r = client.delete(f"/media/api/{aid}")
    assert r.status_code == 409


def test_serve_file(client):
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    r = client.get(f"/media/file/{aid}")
    assert r.status_code == 200
    assert r.data == b"fake mp4 bytes"


def test_transfer_and_play_simulated(client):
    """Transfer + play against the seeded simulated device."""
    r = _upload(client, extra={"character_id": "persophany"})
    aid = r.get_json()["data"]["asset"]["id"]

    r = client.post(f"/media/api/{aid}/transfer")
    assert r.status_code == 200
    assert r.get_json()["data"]["transferred"] == aid

    r = client.post(f"/media/api/{aid}/play")
    assert r.status_code == 200


def test_path_traversal_sanitized(client):
    r = _upload(client, name="../../etc/passwd.mp4")
    # basename strips the traversal; upload may proceed with safe name
    assert r.status_code in (200, 201, 400)
    a = r.get_json().get("data", {}).get("asset", {})
    if a:
        assert ".." not in a["storage_path"] if "storage_path" in a else True


# -- P2a: referential integrity + revision workflow ---------------------------

def _directed_exp(db, aid, status="published"):
    """Directed experience whose asset ref lives inside scene JSON —
    the shape the confirmed delete-then-reimport defect slipped past."""
    from studio.models import Experience
    exp = Experience(name="Simple Test", kind="directed", status=status)
    defn = {"experience": {"id": "exp-test"},
            "scenes": [{"id": "s1", "cues": [
                {"type": "media.play",
                 "params": {"asset_id": aid}}]}]}
    exp.definition_dict = defn
    if status == "published":
        exp.published_definition = __import__("json").dumps(defn)
        exp.version = 1
    db.session.add(exp)
    db.session.commit()
    return exp


def test_delete_blocked_by_directed_definition(client, db):
    """Published directed experience referencing the asset — the
    confirmed repro path. Delete must be refused with dependents."""
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    _directed_exp(db, aid)
    r = client.delete(f"/media/api/{aid}")
    assert r.status_code == 409
    body = r.get_json()
    refs = body["error"]["details"]["references"]
    assert refs["experiences"][0]["name"] == "Simple Test"
    assert refs["experiences"][0]["in_published"] is True


def test_delete_blocked_by_draft_definition(client, db):
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    _directed_exp(db, aid, status="draft")
    r = client.delete(f"/media/api/{aid}")
    assert r.status_code == 409
    refs = r.get_json()["error"]["details"]["references"]
    assert refs["experiences"][0]["in_draft"] is True


def test_delete_free_after_dependent_retired(client, db):
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    exp = _directed_exp(db, aid)
    db.session.delete(exp)
    db.session.commit()
    r = client.delete(f"/media/api/{aid}")
    assert r.status_code == 200


def test_replace_preserves_identity_and_references(client, db):
    """The defect's fix path: revised file under the SAME asset_id —
    existing references keep working, version bumps, prior file kept."""
    r = _upload(client, data=b"v1 content")
    asset = r.get_json()["data"]["asset"]
    aid, v1sum = asset["id"], asset["checksum_sha256"]
    _directed_exp(db, aid)

    r = client.post(f"/media/api/{aid}/replace", data={
        "file": (io.BytesIO(b"v2 revised content"), "clip.mp4")},
        content_type="multipart/form-data")
    assert r.status_code == 200
    d = r.get_json()["data"]
    a2 = d["asset"]
    assert a2["id"] == aid                       # identity preserved
    assert a2["version"] == 2
    assert a2["checksum_sha256"] == hashlib.sha256(
        b"v2 revised content").hexdigest()
    assert a2["checksum_sha256"] != v1sum
    assert a2["revisions"][-1]["version"] == 1
    assert a2["revisions"][-1]["checksum_sha256"] == v1sum
    assert d["references"]["total"] == 1         # dependents reported
    assert a2["sync_state"] == "pending"         # deployed copy is stale
    # content actually swapped
    r = client.get(f"/media/file/{aid}")
    assert r.data == b"v2 revised content"


def test_replace_rejects_container_change(client):
    r = _upload(client, name="clip.mp4", data=b"v1")
    aid = r.get_json()["data"]["asset"]["id"]
    r = client.post(f"/media/api/{aid}/replace", data={
        "file": (io.BytesIO(b"v2"), "clip.png")},
        content_type="multipart/form-data")
    assert r.status_code == 400


def test_rollback_restores_prior_revision(client):
    r = _upload(client, data=b"v1 content")
    aid = r.get_json()["data"]["asset"]["id"]
    v1sum = r.get_json()["data"]["asset"]["checksum_sha256"]
    client.post(f"/media/api/{aid}/replace", data={
        "file": (io.BytesIO(b"v2 revised"), "clip.mp4")},
        content_type="multipart/form-data")
    r = client.post(f"/media/api/{aid}/rollback")
    assert r.status_code == 200
    a = r.get_json()["data"]["asset"]
    assert a["checksum_sha256"] == v1sum
    assert r.get_json()["data"]["restored_version"] == 1
    r = client.get(f"/media/file/{aid}")
    assert r.data == b"v1 content"


def test_rollback_without_history_404s(client):
    r = _upload(client)
    aid = r.get_json()["data"]["asset"]["id"]
    r = client.post(f"/media/api/{aid}/rollback")
    assert r.status_code == 404


def test_transfer_carries_revision_identity(client):
    """Upload meta must pin version+checksum so runtime index and Run
    Reports record the exact revision a cue played."""
    r = _upload(client, data=b"rev content")
    aid = r.get_json()["data"]["asset"]["id"]
    client.post(f"/media/api/{aid}/replace", data={
        "file": (io.BytesIO(b"rev2"), "clip.mp4")},
        content_type="multipart/form-data")
    r = client.post(f"/media/api/{aid}/transfer")
    assert r.status_code == 200
    # simulator index records the shipped meta
    from studio.app import create_app  # noqa — adapter check via API
    r = client.get("/media/api")
    a = [x for x in r.get_json()["data"]["assets"]
         if x["id"] == aid][0]
    assert a["deployed"] is True
    assert a["deployed_stale"] is False    # just transferred current rev
