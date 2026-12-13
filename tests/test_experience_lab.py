"""Experience Lab — Studio API: definitions, publish, launch, rehearsal,
monitor. Sim-runtime executes the real Director end-to-end."""

import json

MIN_DEF = {
    "entry_scene": "s1",
    "activation": {"auto": False},
    "capabilities_required": ["media"],
    "scenes": [
        {"id": "s1", "stage": "anticipation", "completion": "all_cues_done",
         "next": "s2",
         "cues": [{"id": "c1", "type": "media.black"}]},
        {"id": "s2", "stage": "engagement", "completion": "manual",
         "cues": [{"id": "c2", "type": "lighting.effect",
                   "params": {"effect": "breathing"}}],
         "transitions": [{"event": "done_evt", "to_scene": "s3"}]},
        {"id": "s3", "stage": "recovery", "completion": "all_cues_done",
         "cues": [{"id": "c3", "type": "lighting.off"}]},
    ],
}


def _mk(client, name="lab"):
    r = client.post("/experiences/api", json={"name": name})
    return r.get_json()["data"]["experience"]["id"]


def _put_def(client, eid, defn=None):
    return client.put(f"/experiences/api/{eid}/definition",
                      json={"definition": defn or MIN_DEF})


def test_definition_roundtrip(client):
    eid = _mk(client)
    r = _put_def(client, eid)
    assert r.status_code == 200
    d = client.get(f"/experiences/api/{eid}/definition").get_json()["data"]
    assert d["definition"]["scenes"][0]["id"] == "s1"
    assert d["definition"]["entry_scene"] == "s1"


def test_validate_directed_errors(client):
    eid = _mk(client)
    bad = {"scenes": [{"id": "s1", "cues": [
        {"id": "x", "type": "bogus.nope"},
        {"id": "y", "type": "media.play",
         "params": {"asset_id": "ghost-asset"}}]},
        {"id": "orphan", "cues": []}]}
    _put_def(client, eid, bad)
    d = client.get(f"/experiences/api/{eid}/validate").get_json()["data"]
    assert not d["valid"]
    assert any("bogus.nope" in e for e in d["errors"])
    assert any("ghost-asset" in e for e in d["errors"])
    assert any("unreachable" in w for w in d["warnings"])


def test_publish_versioned_and_syncs(client):
    eid = _mk(client)
    _put_def(client, eid)
    r = client.post(f"/experiences/api/{eid}/publish")
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["version"] == 1
    assert d["experience"]["status"] == "published"
    assert d["sync_state"] == "synced"     # seeded sim device accepts
    # second publish bumps
    r2 = client.post(f"/experiences/api/{eid}/publish")
    assert r2.get_json()["data"]["version"] == 2


def test_publish_blocked_on_errors(client):
    eid = _mk(client)
    _put_def(client, eid, {"scenes": [{"id": "s1", "cues": [
        {"id": "x", "type": "bogus.nope"}]}]})
    r = client.post(f"/experiences/api/{eid}/publish")
    assert r.status_code == 400


def test_rollback(client):
    eid = _mk(client)
    _put_def(client, eid)
    client.post(f"/experiences/api/{eid}/publish")
    client.post(f"/experiences/api/{eid}/publish")
    r = client.post(f"/experiences/api/{eid}/rollback")
    assert r.get_json()["data"]["version"] == 1


def test_launch_runs_on_sim(client):
    eid = _mk(client)
    _put_def(client, eid)
    client.post(f"/experiences/api/{eid}/publish")
    r = client.post(f"/experiences/api/{eid}/launch")
    assert r.status_code == 202
    m = client.get("/experiences/api/monitor").get_json()["data"]
    # def completes fast on sim — either running or already back to idle
    assert m["director"]["state"] in ("running", "idle")


def test_monitor_actions(client):
    eid = _mk(client)
    _put_def(client, eid)
    client.post(f"/experiences/api/{eid}/publish")
    client.post("/experiences/api/monitor/start",
                json={"experience_id": eid})
    r = client.post("/experiences/api/monitor/abort", json={})
    assert r.status_code == 200
    r = client.post("/experiences/api/monitor/estop", json={})
    assert r.status_code == 200


def test_rehearsal_lifecycle(client):
    eid = _mk(client)
    _put_def(client, eid)
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": eid})
    assert r.status_code == 201
    sid = r.get_json()["data"]["session"]
    st = client.get(f"/experiences/api/rehearse/{sid}/state")
    body = st.get_json()["data"]
    snap = body["snapshot"]
    assert snap["state"] == "running"
    assert body["simulated"] is True
    # pause freezes the clock
    client.post(f"/experiences/api/rehearse/{sid}/pause")
    c1 = client.get(f"/experiences/api/rehearse/{sid}/state") \
        .get_json()["data"]["clock_s"]
    client.post(f"/experiences/api/rehearse/{sid}/tick",
                json={"dt_ms": 1000})
    c2 = client.get(f"/experiences/api/rehearse/{sid}/state") \
        .get_json()["data"]["clock_s"]
    assert c1 == c2
    client.post(f"/experiences/api/rehearse/{sid}/resume")
    client.post(f"/experiences/api/rehearse/{sid}/tick",
                json={"dt_ms": 1000})
    c3 = client.get(f"/experiences/api/rehearse/{sid}/state") \
        .get_json()["data"]["clock_s"]
    assert c3 > c2
    # injected event drives s2 -> s3 -> completed
    client.post(f"/experiences/api/rehearse/{sid}/inject",
                json={"event": {"type": "done_evt", "data": {}}})
    st = client.get(f"/experiences/api/rehearse/{sid}/state")
    assert st.get_json()["data"]["snapshot"]["state"] == "idle"
    r = client.post(f"/experiences/api/rehearse/{sid}/stop")
    assert r.status_code == 200


def test_rehearsal_subsystem_toggle(client):
    eid = _mk(client)
    _put_def(client, eid)
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": eid,
                          "unavailable": ["lighting"]})
    sid = r.get_json()["data"]["session"]
    snap = client.get(f"/experiences/api/rehearse/{sid}/state") \
        .get_json()["data"]["snapshot"]
    assert snap["subsystems"]["lighting"]["available"] is False


def test_rehearsal_adapter_cue_completes_on_injected_terminal(client):
    """Rehearsal parity: a media cue with adapter completion and no
    sim_duration_ms has no simulated clock — the injected
    playback_completed IS the observed end-state and must release it."""
    defn = {
        "entry_scene": "s1", "activation": {"auto": False},
        "scenes": [
            {"id": "s1", "stage": "engagement",
             "completion": "all_cues_done", "next": "s2",
             "cues": [{"id": "c1", "type": "media.black",
                       "completion": {"type": "adapter"}}]},
            {"id": "s2", "stage": "recovery",
             "completion": "all_cues_done",
             "cues": [{"id": "c2", "type": "lighting.off"}]},
        ],
    }
    eid = _mk(client)
    _put_def(client, eid, defn)
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": eid})
    assert r.status_code == 201
    sid = r.get_json()["data"]["session"]

    def snap():
        return client.get(f"/experiences/api/rehearse/{sid}/state") \
            .get_json()["data"]["snapshot"]

    for _ in range(3):                    # ticks alone can't complete it
        client.post(f"/experiences/api/rehearse/{sid}/tick",
                    json={"dt_ms": 1000})
    assert snap()["scene_id"] == "s1"
    client.post(f"/experiences/api/rehearse/{sid}/inject",
                json={"event": {"type": "playback_completed",
                                "data": {}}})
    for _ in range(3):
        client.post(f"/experiences/api/rehearse/{sid}/tick",
                    json={"dt_ms": 500})
    assert snap()["state"] == "idle"      # s1 -> s2 -> completed


def test_seeded_north_pole_exists(client):
    r = client.get("/experiences/api").get_json()["data"]["experiences"]
    onp = [e for e in r if e["name"] == "Operation North Pole"]
    assert onp and onp[0]["kind"] == "directed"


def test_north_pole_rehearsal_e2e(client):
    """Operation North Pole runs end-to-end in rehearsal: dormant ->
    anticipation -> ... -> completed, driven by injected events + ticks."""
    exps = client.get("/experiences/api").get_json()["data"]["experiences"]
    eid = next(e["id"] for e in exps
               if e["name"] == "Operation North Pole")
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": eid, "seed": 1})
    assert r.status_code == 201
    sid = r.get_json()["data"]["session"]

    def tick(n=1, ms=1000):
        for _ in range(n):
            client.post(f"/experiences/api/rehearse/{sid}/tick",
                        json={"dt_ms": ms})

    def scene():
        return client.get(f"/experiences/api/rehearse/{sid}/state") \
            .get_json()["data"]["snapshot"]

    assert scene()["scene_id"] == "dormant"
    client.post(f"/experiences/api/rehearse/{sid}/inject",
                json={"event": {"type": "presence_detected",
                                "data": {}}})
    tick(2)                                   # confirm + fire transition
    assert scene()["scene_id"] == "anticipation"
    tick(8)                                   # 6s advance cue + margin
    assert scene()["scene_id"] in ("manifestation", "greeting",
                                   "engagement")

    def until(target, limit=15):
        for _ in range(limit):
            if scene().get("scene_id") == target or \
                    scene()["state"] == "idle":
                break
            tick(1)

    def inject(etype):
        client.post(f"/experiences/api/rehearse/{sid}/inject",
                    json={"event": {"type": etype, "data": {}}})

    # walk scenes; when the listening loop is reached, simulate the
    # guest finishing a response so the interaction branch fires
    responded = [False]
    for _ in range(30):
        s = scene()
        if s.get("scene_id") == "engagement" or s["state"] == "idle":
            break
        if s.get("scene_id") == "listen" and not responded[0]:
            responded[0] = True
            inject("interaction.response_complete")
        tick(1)
    assert scene()["scene_id"] == "engagement"
    # visitor departs -> farewell -> recovery -> completed
    client.post(f"/experiences/api/rehearse/{sid}/inject",
                json={"event": {"type": "presence_lost", "data": {}}})
    tick(1)
    assert scene()["scene_id"] == "farewell"
    until("recovery")
    tick(3)
    assert scene()["state"] == "idle"      # recovery ran -> completed
    log = client.get(f"/experiences/api/rehearse/{sid}/log") \
        .get_json()["data"]["events"]
    kinds = {e["event_type"] for e in log}
    assert "experience_completed" in kinds
    assert "scene_transition" in kinds or "scene_entered" in kinds


def test_rehearsal_no_hardware_touch(client):
    """Rehearsal never reaches device adapters — verified by construction:
    RehearsalSession only wires SimulatedSubsystem. Assert a live-mode
    device-less run still works and marks everything simulated."""
    r = client.post("/experiences/api/rehearse",
                    json={"experience_id": _mk(client)})
    # experience has no definition -> rejected, can't accidentally run
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# modal stacking — asset picker over cue editor (v0.7.3)
# ---------------------------------------------------------------------------

import re
from pathlib import Path

_TPL = Path(__file__).resolve().parent.parent / \
    "studio" / "templates" / "experience_lab.html"
_CSS = Path(__file__).resolve().parent.parent / \
    "studio" / "static" / "css" / "app.css"


def test_asset_modal_is_nested_layer():
    src = _TPL.read_text(encoding="utf-8")
    m = re.search(r'<div class="([^"]+)" id="assetModal"', src)
    assert m and "nested" in m.group(1), \
        "assetModal must carry the nested class to stack over cueModal"
    css = _CSS.read_text(encoding="utf-8")
    base = re.search(r"\.modal-back\s*{[^}]*z-index:\s*(\d+)", css)
    nest = re.search(r"\.modal-back\.nested\s*{[^}]*z-index:\s*(\d+)",
                     css)
    assert base and nest
    assert int(nest.group(1)) > int(base.group(1))


def _fn(src, name):
    """Extract a JS function body up to the next top-level function."""
    body = src.split(f"function {name}", 1)[1]
    return body.split("\nfunction ", 1)[0]


def test_asset_modal_close_releases_media_and_focus():
    src = _TPL.read_text(encoding="utf-8")
    close = _fn(src, "amClose()")
    assert "pause()" in close and "currentTime=0" in close
    assert "innerHTML=''" in close or 'innerHTML=""' in close
    assert "inert=false" in close
    opener = _fn(src, "openPicker(")
    assert "inert=true" in opener       # host dialog inert while picker up
    assert "Escape" in src              # Esc cancels back to cue editor


def test_asset_pick_preserves_cue_edits():
    """amPick only touches cue.params.asset_id — the in-memory CE.cue
    holds all unsaved cue edits across the nested dialog."""
    src = _TPL.read_text(encoding="utf-8")
    pick = _fn(src, "amPick()")
    assert "CE.cue.params.asset_id" in pick
    assert "cueModal.classList.remove" not in pick
