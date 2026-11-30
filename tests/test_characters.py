import io


def test_seeded_characters(client):
    r = client.get("/characters/api")
    assert r.status_code == 200
    ids = [c["id"] for c in r.get_json()["data"]["characters"]]
    assert "persophany" in ids and "orion" in ids


def test_character_crud(client):
    r = client.post("/characters/api", json={"name": "Test Imp",
                                             "title": "Mischief"})
    assert r.status_code == 201
    cid = r.get_json()["data"]["character"]["id"]
    assert cid == "test-imp"

    r = client.put(f"/characters/api/{cid}",
                   json={"personality": "curious", "capabilities": ["a", "b"]})
    assert r.status_code == 200
    c = r.get_json()["data"]["character"]
    assert c["personality"] == "curious" and c["capabilities"] == ["a", "b"]

    r = client.post(f"/characters/api/{cid}/archive")
    assert r.get_json()["data"]["status"] == "archived"

    r = client.post(f"/characters/api/{cid}/duplicate")
    assert r.status_code == 201

    r = client.delete(f"/characters/api/{cid}")
    assert r.status_code == 200


def test_character_validation(client):
    r = client.post("/characters/api", json={})
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "validation_error"


def test_character_portrait_upload(client):
    data = {"kind": "portrait",
            "file": (io.BytesIO(b"\x89PNG fake"), "pic.png")}
    r = client.post("/characters/api/persophany/upload", data=data,
                    content_type="multipart/form-data")
    assert r.status_code == 200

    # bad extension rejected
    data = {"kind": "portrait",
            "file": (io.BytesIO(b"x"), "evil.exe")}
    r = client.post("/characters/api/persophany/upload", data=data,
                    content_type="multipart/form-data")
    assert r.status_code == 400


def test_response_library(client):
    r = client.get("/characters/api/persophany/responses")
    assert r.status_code == 200
    assert len(r.get_json()["data"]["responses"]) >= 3

    r = client.post("/characters/api/persophany/responses",
                    json={"category": "acknowledgment", "text": "Hmm…"})
    assert r.status_code == 201
    rid = r.get_json()["data"]["response"]["id"]

    r = client.post("/characters/api/persophany/responses",
                    json={"category": "bogus", "text": "x"})
    assert r.status_code == 400

    r = client.delete(f"/characters/api/responses/{rid}")
    assert r.status_code == 200


def test_delete_with_dependencies_blocked(client, db):
    from studio.models import MediaAsset
    a = MediaAsset(id="dep1", name="dep", asset_type="video",
                   character_id="persophany")
    db.session.add(a)
    db.session.commit()
    r = client.delete("/characters/api/persophany")
    assert r.status_code == 409
