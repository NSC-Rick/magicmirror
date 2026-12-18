"""Asset deployment reliability — transfer diagnostics, duplicate/in-
flight guards, truncation/corruption cleanup, Studio reconcile-after-
timeout, streaming multipart, and event-log rotation."""
import hashlib
import io
import os
import threading
import uuid

import pytest

from runtime.asset_manager import AssetManager

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def rt_app(tmp_path):
    """Runtime app + ctx in one fixture — conftest's runtime_client and
    runtime_ctx are separate app instances, so upload events logged by
    the client's app are invisible to the other's EventManager."""
    from runtime.config import Config as RuntimeConfig
    from runtime.main import create_app as create_runtime_app
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": "test-token",
        "media_dir": str(tmp_path / "rt_media"),
        "log_file": str(tmp_path / "logs" / "rt.log"),
        "player": "null",
        "state_timeouts": {},
    })
    app = create_runtime_app(cfg)
    return app, app.test_client()


def _rt_upload(client, aid, payload=b"payload bytes", checksum=None,
               extra=None):
    data = {"asset_id": aid,
            "file": (io.BytesIO(payload), "clip.mp4")}
    if checksum:
        data["checksum_sha256"] = checksum
    if extra:
        data.update(extra)
    return client.post("/api/v1/assets/upload", headers=AUTH, data=data,
                       content_type="multipart/form-data")


# -- runtime upload endpoint --------------------------------------------------

def test_upload_logs_staged_events(rt_app):
    app, client = rt_app
    payload = b"video bytes for staging"
    r = _rt_upload(client, "vid-stage", payload,
                   checksum=hashlib.sha256(payload).hexdigest(),
                   extra={"file_size": str(len(payload))})
    assert r.status_code == 201
    kinds = [e["event_type"] for e in app.ctx.events.list(50)]
    assert "asset_upload_start" in kinds
    assert "asset_upload_body" in kinds
    assert "asset_upload_complete" in kinds


def test_upload_truncated_rejected(rt_app):
    _, client = rt_app
    payload = b"short"
    r = _rt_upload(client, "vid-trunc", payload,
                   checksum=hashlib.sha256(payload).hexdigest(),
                   extra={"file_size": str(len(payload) + 100)})
    assert r.status_code == 422


def test_upload_bad_checksum_rejected(rt_app):
    _, client = rt_app
    r = _rt_upload(client, "vid-bad", b"data", checksum="0" * 64)
    assert r.status_code == 422


def test_store_part_cleaned_on_mid_read_failure(tmp_path):
    am = AssetManager(tmp_path / "m")

    class Boom:
        def read(self, n):
            raise OSError("connection reset mid-body")

    with pytest.raises(OSError):
        am.store(Boom(), "vid-x", "v.mp4")
    assert not list((tmp_path / "m").glob("*.part"))
    assert am.get("vid-x") is None


def test_store_part_cleaned_on_checksum_mismatch(tmp_path):
    am = AssetManager(tmp_path / "m")
    with pytest.raises(ValueError):
        am.store(io.BytesIO(b"data"), "vid-y", "v.mp4",
                 checksum="0" * 64)
    assert not list((tmp_path / "m").glob("*.part"))
    assert am.get("vid-y") is None


def test_store_existing_asset_survives_failed_replace(tmp_path):
    am = AssetManager(tmp_path / "m")
    am.store(io.BytesIO(b"v1"), "vid-z", "v.mp4")
    with pytest.raises(ValueError):
        am.store(io.BytesIO(b"corrupt"), "vid-z", "v.mp4",
                 checksum="0" * 64)
    # prior deployed file intact and still indexed
    assert am.path_for("vid-z").read_bytes() == b"v1"


def test_upload_dedup_guard(rt_app):
    app, _ = rt_app
    am = app.ctx.assets
    assert am.begin_upload("a1") is True
    assert am.begin_upload("a1") is False    # concurrent same-asset → 409
    am.end_upload("a1")
    assert am.begin_upload("a1") is True
    am.end_upload("a1")


# -- streaming multipart encoder ----------------------------------------------

def test_multipart_stream_structure(tmp_path):
    from studio.services.device_client import RuntimeClient
    f = tmp_path / "clip.mp4"
    payload = b"\x00\x01" * 70000   # ~140KB, non-text
    f.write_bytes(payload)
    body, length, ctype = RuntimeClient._multipart_stream(
        {"asset_id": "a9", "name": "Clip"}, str(f))
    assert "boundary=" in ctype
    raw = body.read()                  # file-like, drains to EOF
    assert body.read() == b""
    assert len(raw) == length          # declared Content-Length exact
    assert payload in raw              # file bytes streamed verbatim
    assert raw.endswith(b"--\r\n")     # closing boundary
    assert b'name="asset_id"' in raw and b'a9' in raw
    # incremental reads across segment boundaries deliver exactly the
    # declared length and the verbatim payload
    body2, length2, _ = RuntimeClient._multipart_stream(
        {"asset_id": "a9"}, str(f))
    chunks, pos = [], 0
    while True:
        c = body2.read(8192)
        if not c:
            break
        chunks.append(c)
        pos += len(c)
    joined = b"".join(chunks)
    assert pos == length2 and payload in joined
    assert joined.endswith(b"--\r\n")


# -- live werkzeug transport (the production-400 regression) -------------------

def _live_upload_server():
    """A REAL werkzeug HTTP server — the test_client path never exercised
    the wire framing that produced the chunked-encoding 400 in prod."""
    from flask import Flask, jsonify, request
    from werkzeug.serving import make_server
    app = Flask("livetest")
    seen = {}

    @app.route("/api/v1/assets/upload", methods=["POST"])
    def up():
        seen["content_length"] = request.content_length
        seen["te"] = request.headers.get("Transfer-Encoding")
        seen["auth"] = request.headers.get("Authorization")
        f = request.files.get("file")
        meta = request.form.to_dict()
        seen["meta"] = meta
        seen["bytes"] = len(f.read()) if f else -1
        return jsonify(ok := {"ok": True, "data": {
            "asset_id": meta.get("asset_id"), "size": seen["bytes"],
            "checksum_verified": True}})

    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", seen


def test_live_upload_small_file(tmp_path):
    server, url, seen = _live_upload_server()
    try:
        from studio.services.device_client import RuntimeClient
        f = tmp_path / "small.mp4"
        f.write_bytes(b"tiny clip")
        r = RuntimeClient(url, "test-token").upload_asset(
            str(f), {"asset_id": "s1", "name": "s"})
        assert r["data"]["size"] == len(b"tiny clip")
        assert seen["te"] is None                 # never chunked
        assert seen["content_length"] is not None
        assert seen["auth"] == "Bearer test-token"
        assert seen["meta"]["asset_id"] == "s1"
    finally:
        server.shutdown()


def test_live_upload_58mb_file(tmp_path):
    """Representative production-size clip through the real wire path."""
    server, url, seen = _live_upload_server()
    try:
        from studio.services.device_client import RuntimeClient
        f = tmp_path / "big.mp4"
        block = os.urandom(1024 * 1024)
        with open(f, "wb") as fh:
            for _ in range(58):
                fh.write(block)
        r = RuntimeClient(url, "test-token").upload_asset(
            str(f), {"asset_id": "b1"})
        assert r["data"]["size"] == 58 * 1024 * 1024
        assert seen["te"] is None
        # Content-Length covers framing + payload — bounded overhead
        overhead = seen["content_length"] - seen["bytes"]
        assert 0 < overhead < 8192
    finally:
        server.shutdown()


def test_multipart_stream_short_source_raises(tmp_path):
    """A file that shrinks below its declared size mid-upload must FAIL
    LOUDLY — returning b"" early would silently truncate the body while
    Content-Length stays exact, deadlocking client and server."""
    from studio.services.device_client import RuntimeClient
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x" * 10000)
    body, length, _ = RuntimeClient._multipart_stream(
        {"asset_id": "a10"}, str(f))
    head = body.read(2000)          # consume framing head
    assert head
    with open(f, "wb") as fh:       # shrink mid-transfer
        fh.write(b"y" * 100)
    with pytest.raises(OSError, match="exhausted"):
        body.read(65536)
    assert body.tell() < length


def test_upload_asset_error_reports_emitted_bytes(tmp_path,
                                                  monkeypatch):
    """Client-side failures must carry emitted/total bytes + elapsed —
    the diagnostic the production 470s stall was missing."""
    from studio.services.device_client import DeviceError, RuntimeClient
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"z" * 5000)
    client = RuntimeClient("http://127.0.0.1:1", "tok")

    emitted = {}

    def dead_wire(method, path, **kw):
        body = kw.get("data")
        emitted["n"] = len(body.read(1234))
        raise DeviceError("connection failed: Read timed out")

    monkeypatch.setattr(client, "_request", dead_wire)
    with pytest.raises(DeviceError) as ei:
        client.upload_asset(str(f), {"asset_id": "a11"})
    msg = str(ei.value)
    assert f"emitted {emitted['n']}/" in msg
    assert "Read timed out" in msg


# -- real runtime app over the wire: truncation + throttle --------------------

def _live_runtime_server(tmp_path):
    """The REAL runtime Flask app on a real werkzeug socket — exercises
    environ wrapping, werkzeug parsing and the event pipeline that the
    test_client short-circuits."""
    from runtime.config import Config as RuntimeConfig
    from runtime.main import create_app as create_runtime_app
    from werkzeug.serving import make_server
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": "test-token",
        "media_dir": str(tmp_path / "rt_media"),
        "log_file": str(tmp_path / "logs" / "rt.log"),
        "player": "null",
        "state_timeouts": {},
    })
    app = create_runtime_app(cfg)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", app


def _sock_read_response(s):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def test_live_truncated_body_reports_disconnected(tmp_path):
    """Client dies mid-body -> server must log the exact exception class
    and bytes consumed (the production 54MB/85MB cutoff)."""
    import socket
    server, url, app = _live_runtime_server(tmp_path)
    try:
        host, port = url.split("//")[1].split(":")
        declared = 4000
        s = socket.create_connection((host, int(port)), timeout=10)
        s.sendall(
            b"POST /api/v1/assets/upload HTTP/1.1\r\n"
            b"Host: x\r\n"
            b"Authorization: Bearer test-token\r\n"
            b"Content-Type: multipart/form-data; boundary=mmx\r\n"
            + f"Content-Length: {declared}\r\n\r\n".encode()
            + b"--mmx\r\npartial-body" + b"B" * 1500)
        s.shutdown(socket.SHUT_WR)
        resp = _sock_read_response(s)
        s.close()
        assert b" 400" in resp
        failed = [e for e in app.ctx.events.list(50)
                  if e["event_type"] == "asset_upload_failed"]
        assert failed, "no failure event logged for truncated body"
        d = failed[-1]["data"] or {}
        assert d["exception_class"] == "ClientDisconnected"
        assert d["bytes_consumed"] < declared
        assert d["content_length"] == declared
        assert d["stage"] == "receive"
    finally:
        server.shutdown()


def test_live_throttled_upload_succeeds(tmp_path):
    """A slow-but-progressing body (~100KB/s effective) must complete —
    the runtime must not prematurely kill a sluggish link."""
    import socket, time
    server, url, app = _live_runtime_server(tmp_path)
    try:
        host, port = url.split("//")[1].split(":")
        payload = os.urandom(64 * 1024)
        chk = hashlib.sha256(payload).hexdigest()
        bnd = "mmthrottle"
        body = (
            f"--{bnd}\r\nContent-Disposition: form-data; "
            f'name="asset_id"\r\n\r\nthrottle-1\r\n'
            f"--{bnd}\r\nContent-Disposition: form-data; "
            f'name="checksum_sha256"\r\n\r\n{chk}\r\n'
            f"--{bnd}\r\nContent-Disposition: form-data; "
            f'name="file"; filename="t.mp4"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + payload + f"\r\n--{bnd}--\r\n".encode()
        s = socket.create_connection((host, int(port)), timeout=15)
        s.sendall(
            b"POST /api/v1/assets/upload HTTP/1.1\r\n"
            b"Host: x\r\n"
            b"Authorization: Bearer test-token\r\n"
            + f"Content-Type: multipart/form-data; "
              f"boundary={bnd}\r\n".encode()
            + f"Content-Length: {len(body)}\r\n\r\n".encode())
        off = 0
        while off < len(body):                    # ~1KB bursts
            s.sendall(body[off:off + 1024])
            off += 1024
            time.sleep(0.005)
        resp = _sock_read_response(s)
        s.close()
        assert b" 201" in resp
        kinds = [e["event_type"] for e in app.ctx.events.list(50)]
        assert "asset_upload_complete" in kinds
        with app.test_client() as c:
            idx = c.get("/api/v1/assets", headers=AUTH).get_json()
        entry = next(a for a in idx["data"]["assets"]
                     if a["asset_id"] == "throttle-1")
        assert entry["checksum_sha256"] == chk
    finally:
        server.shutdown()


# -- Studio api_transfer: reconcile + meta ------------------------------------

def _asset(db, **kw):
    from studio.models import MediaAsset
    kw.setdefault("id", uuid.uuid4().hex)
    kw.setdefault("name", "Clip")
    kw.setdefault("asset_type", "video")
    kw.setdefault("category", "greeting")
    kw.setdefault("character_id", "persophany")
    kw.setdefault("checksum_sha256", hashlib.sha256(b"clip").hexdigest())
    kw.setdefault("storage_path", f"fake/{kw['id']}.mp4")
    kw.setdefault("file_size", 58 * 1024 * 1024)
    a = MediaAsset(**kw)
    db.session.add(a)
    db.session.commit()
    return a


def _sim_device(client):
    devices = client.get("/devices/api").get_json()["data"]["devices"]
    return [d for d in devices if d["mode"] == "simulated"][0]


def _place_file(studio_app, asset):
    from studio.services.storage import get_storage
    with studio_app.app_context():
        storage = get_storage()
        p = storage.path_for(asset.storage_path)
        import os
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(b"clip")


def test_transfer_success_sends_size_and_checksum(studio_app, client, db):
    dev = _sim_device(client)
    a = _asset(db)
    _place_file(studio_app, a)
    r = client.post(f"/media/api/{a.id}/transfer",
                    json={"device_id": dev["id"]})
    assert r.status_code == 200, r.get_json()
    # sim index recorded the shipped meta — includes file_size + checksum
    from studio.models import Device
    from studio.services.adapter import get_adapter
    with studio_app.app_context():
        d = db.session.get(Device, dev["id"])
        entry = get_adapter(d)._assets[a.id]
    assert entry["checksum_sha256"] == a.checksum_sha256
    assert entry["file_size"] == a.file_size


def test_transfer_timeout_reconciles_deployed(studio_app, client, db,
                                              monkeypatch):
    """Client timeout after the runtime stored the asset — reconcile
    against the device index instead of reporting a blind failure."""
    dev = _sim_device(client)
    a = _asset(db)
    _place_file(studio_app, a)
    from studio.models import Device
    from studio.services.adapter import get_adapter
    from studio.services.device_client import DeviceError
    with studio_app.app_context():
        adapter = get_adapter(db.session.get(Device, dev["id"]))
        # runtime already holds the current revision — response was lost
        adapter._assets[a.id] = {
            "asset_id": a.id, "checksum_sha256": a.checksum_sha256}
    monkeypatch.setattr(
        adapter, "upload_asset",
        lambda *a_, **k_: (_ for _ in ()).throw(
            DeviceError("connection failed: Read timed out",
                        code="connection_error")))
    r = client.post(f"/media/api/{a.id}/transfer",
                    json={"device_id": dev["id"]})
    body = r.get_json()
    assert body["ok"] is True
    assert body["data"]["reconciled"] is True
    a2 = client.get(f"/media/api/{a.id}").get_json()["data"]["asset"]
    assert a2["sync_state"] == "synced"


def test_transfer_failure_not_deployed_returns_502(studio_app, client, db,
                                                   monkeypatch):
    dev = _sim_device(client)
    a = _asset(db)
    _place_file(studio_app, a)
    from studio.models import Device
    from studio.services.adapter import get_adapter
    from studio.services.device_client import DeviceError
    with studio_app.app_context():
        adapter = get_adapter(db.session.get(Device, dev["id"]))
    monkeypatch.setattr(
        adapter, "upload_asset",
        lambda *a_, **k_: (_ for _ in ()).throw(
            DeviceError("connection failed: Read timed out",
                        code="connection_error")))
    r = client.post(f"/media/api/{a.id}/transfer",
                    json={"device_id": dev["id"]})
    assert r.status_code == 502


# -- event log rotation --------------------------------------------------------

def test_event_log_rotates(tmp_path):
    from runtime.event_manager import EventManager
    lf = tmp_path / "rt.log"
    ev = EventManager(str(lf), max_bytes=2048, backup_count=2)
    for _ in range(80):
        ev.log("test", "x" * 100)
    ev._handler.flush()
    # rotated archive exists and active file stays bounded
    backups = sorted(tmp_path.glob("rt.log.*"))
    assert backups, "no rotated backups produced"
    assert lf.stat().st_size < 2048 + 512


def test_event_log_unbounded_when_disabled(tmp_path):
    from runtime.event_manager import EventManager
    lf = tmp_path / "rt2.log"
    ev = EventManager(str(lf))            # legacy append behavior
    ev.log("test", "hello")
    assert lf.read_text().count("hello") == 1
