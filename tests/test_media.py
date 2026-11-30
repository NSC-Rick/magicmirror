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
