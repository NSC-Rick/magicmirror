"""Production Reports — storyboard, script & technical cue sheet (v0.9).

Covers the pure builder (shared/production_report.py) against the
seeded Operation North Pole definition plus Studio route contracts.
"""

import json

import pytest

from shared.production_report import (
    build_report, cue_row, flow_graph, scene_estimate, _norm_defn)
from studio.seed_experience import NORTH_POLE


def _meta(**kw):
    m = {"id": "onp-001", "name": "Operation North Pole", "version": 3,
         "status": "published", "which": "draft",
         "generated_at": "2026-12-15T00:00:00+00:00",
         "character": {"id": "santa", "name": "Santa Claus"}}
    m.update(kw)
    return m


def _clip_res():
    """Resolver with two fake library assets."""
    lib = {
        "a1": {"asset_id": "a1", "id": "a1", "name": "greeting.mp4",
               "asset_type": "video", "duration_sec": 4.0, "version": 2,
               "preview_url": "/media/file/a1"},
        "bells.mp3": {"asset_id": "bells.mp3", "id": "bells.mp3",
                      "name": "sleigh_bells", "asset_type": "audio",
                      "duration_sec": 6.0, "version": 1,
                      "preview_url": "/media/file/bells.mp3"},
    }
    return {"asset": lambda i: lib.get(i),
            "asset_by_name": lambda n: next(
                (a for a in lib.values() if a["name"] == n), None),
            "assets_by_category": lambda c, ch=None: [],
            "duration": lambda c: None}


def _defn(**extra):
    d = {
        "entry_scene": "a",
        "scenes": [
            {"id": "a", "name": "Open", "stage": "manifestation",
             "completion": "all_cues_done", "next": "b",
             "synopsis": "Santa appears.", "intent": "Wonder.",
             "character": "Santa", "location": "The Mirror",
             "dialogue": "Ho ho ho!",
             "production_notes": "Watch the glitter timing.",
             "thumb_ts": 2.0,
             "cues": [
                 {"id": "play", "type": "media.play",
                  "params": {"asset_id": "a1", "dialogue": True,
                             "line": "Hello there!"},
                  "required": True,
                  "completion": {"type": "adapter"}},
                 {"id": "bells", "type": "audio.play",
                  "params": {"clip": "sleigh_bells", "bus": "sound_effects",
                             "duration_s": 6}},
             ],
             "transitions": [
                 {"event": "playback_completed", "to_scene": "b"}],
             "timeout_s": 20, "timeout_behavior": "next"},
            {"id": "b", "name": "Listen", "stage": "engagement",
             "completion": "manual",
             "cues": [
                 {"id": "aw", "type": "interaction.await",
                  "params": {"prompt": "Have you been good?",
                             "expects": ["yes", "no"],
                             "fallback_line": "Hmm, no answer."}},
                 {"id": "br", "type": "control.branch",
                  "params": {"condition": {"field": "presence",
                                           "op": "eq",
                                           "value": "present"},
                             "then": {"to_scene": "c"},
                             "else": {"to_scene": "a"}}}],
             "transitions": [
                 {"event": "interaction.timeout", "to_scene": "c"}],
             "timeout_s": 30, "timeout_behavior": "departure"},
            {"id": "c", "name": "Bye", "stage": "departure",
             "completion": "all_cues_done",
             "cues": [{"id": "blk", "type": "media.black",
                       "required": True}]},
        ],
    }
    d.update(extra)
    return d


# ------------------------------------------------------------- builder

class TestBuilder:
    def test_scene_enrichment(self):
        r = build_report(_defn(), _meta(), res=_clip_res())
        s = r["scenes"][0]
        assert s["num"] == 1 and s["name"] == "Open"
        assert s["synopsis"] == "Santa appears."
        assert s["intent"] == "Wonder."
        assert s["character"] == "Santa" and s["location"] == "The Mirror"
        assert s["production_notes"].startswith("Watch")
        assert s["thumb_ts"] == 2.0
        assert s["timeout_target"] == "b"
        assert s["transitions"][0]["event"] == "playback_completed"

    def test_thumb_picks_first_media_asset(self):
        r = build_report(_defn(), _meta(), res=_clip_res())
        th = r["scenes"][0]["thumb"]
        assert th["kind"] == "video" and th["asset_id"] == "a1"
        assert th["ts"] == 2.0 and th["custom"] is True

    def test_thumb_default_ts_uses_duration(self):
        d = _defn()
        d["scenes"][0].pop("thumb_ts")
        r = build_report(d, _meta(), res=_clip_res())
        th = r["scenes"][0]["thumb"]
        assert th["ts"] == pytest.approx(1.2)   # 30% of 4.0s
        assert th["custom"] is False

    def test_thumb_missing_asset(self):
        d = _defn()
        d["scenes"][0]["cues"][0]["params"]["asset_id"] = "nope"
        r = build_report(d, _meta(), res=_clip_res())
        th = r["scenes"][0]["thumb"]
        assert th["kind"] == "missing"
        assert any("nope" in w for w in r["warnings"])
        assert r["counts"]["missing_assets"] == 1

    def test_cue_rows(self):
        r = build_report(_defn(), _meta(), res=_clip_res())
        rows = r["scenes"][0]["cues"]
        play = next(x for x in rows if x["id"] == "play")
        assert play["required"] and play["asset"]["version"] == 2
        assert play["line"] == "Hello there!"
        bells = next(x for x in rows if x["id"] == "bells")
        assert bells["duration_s"] == 6.0
        assert "bus sound_effects" in bells["detail"]

    def test_script_blocks(self):
        r = build_report(_defn(), _meta(), res=_clip_res())
        a, b = r["scenes"][0], r["scenes"][1]
        dlg = [x for x in a["script"] if x["kind"] == "dialogue"]
        assert dlg[0]["text"] == "Hello there!"
        listen = [x for x in b["script"] if x["kind"] == "listen"]
        assert listen and listen[0]["prompt"] == "Have you been good?"
        assert listen[0]["expects"] == ["yes", "no"]
        assert listen[0]["fallback"] == "Hmm, no answer."
        branch = [x for x in b["script"] if x["kind"] == "branch"]
        assert branch[0]["then"] == "c" and branch[0]["else"] == "a"

    def test_missing_dialogue_marked_not_invented(self):
        d = _defn()
        d["scenes"][0]["cues"][0]["params"].pop("line")
        d["scenes"][0].pop("dialogue")
        r = build_report(d, _meta(), res=_clip_res())
        dlg = [x for x in r["scenes"][0]["script"] if x["kind"] == "dialogue"]
        assert dlg and dlg[0]["text"] is None and dlg[0]["missing"] is True
        assert r["scenes"][0].get("script_missing") is True

    def test_alt_lines(self):
        d = _defn()
        d["scenes"][0]["cues"][0]["params"]["alt_lines"] = ["Hi!", "Hey!"]
        r = build_report(d, _meta(), res=_clip_res())
        alts = [x for x in r["scenes"][0]["script"] if x["kind"] == "alt"]
        assert [a["text"] for a in alts] == ["Hi!", "Hey!"]

    def test_estimated_duration(self):
        r = build_report(_defn(), _meta(), res=_clip_res())
        # media cue duration via resolver? duration fn returns None;
        # bells has duration_s=6 → max(4? no — duration() returns None
        # for media... play has no sim_duration_ms → d=None but
        # asset duration not used: duration fn returns None) → bells 6s
        assert r["scenes"][0]["est_duration_s"] == 6.0


# -------------------------------------------------------------- ONP seed

class TestNorthPole:
    def test_full_build(self):
        r = build_report(NORTH_POLE, _meta(), res=_clip_res())
        assert r["counts"]["scenes"] == 12
        assert r["scenes"][0]["id"] == "dormant"
        # every scene got a model + script list + cue rows
        assert all("script" in s and "cues" in s for s in r["scenes"])
        # listen scene's transitions recorded
        listen = next(s for s in r["scenes"] if s["id"] == "listen")
        assert {t["to_scene"] for t in listen["transitions"]} == {
            "responded", "no_response"}
        assert listen["timeout_target"] == "farewell"  # departure stage

    def test_flow_loops_safe(self):
        # cyclic + unreachable scenes must terminate and layer
        d = _defn()
        d["scenes"][1]["transitions"].append(
            {"event": "go_back", "to_scene": "a"})   # cycle b→a
        d["scenes"].append({"id": "orphan", "name": "Orphan",
                            "stage": "engagement", "cues": []})
        fl = flow_graph(d["scenes"], "a")
        ids = {n["id"] for n in fl["nodes"]}
        assert {"a", "b", "c", "orphan", "__start__",
                "__completed__", "__aborted__"} <= ids
        assert fl["width"] > 0 and fl["height"] > 0
        # every edge has endpoints + midpoint
        assert all({"x1", "y1", "x2", "y2", "lx", "ly"} <= set(e)
                   for e in fl["edges"])

    def test_timeout_targets(self):
        r = build_report(NORTH_POLE, _meta(), res=_clip_res())
        by_id = {s["id"]: s for s in r["scenes"]}
        assert by_id["dormant"]["timeout_target"] == "__aborted__"
        assert by_id["anticipation"]["timeout_target"] == "__completed__"
        assert by_id["listen"]["timeout_target"] == "farewell"
        assert by_id["manifestation"]["timeout_target"] == "greeting"

    def test_compiled_wrapper_accepted(self):
        compiled = {"experience": {"id": "onp-001",
                                   "entry_scene": "dormant"},
                    "scenes": NORTH_POLE["scenes"]}
        r = build_report(compiled, _meta(which="published"),
                         res=_clip_res())
        assert r["scenes"][0]["id"] == "dormant"
        assert r["meta"]["which"] == "published"


# --------------------------------------------------------- Studio routes

def _mk_exp(db):
    from studio.models import Experience
    exp = Experience(name="Test XP", kind="directed", status="draft",
                     description="demo")
    exp.definition_dict = _defn()
    db.session.add(exp)
    db.session.commit()
    return exp


class TestRoutes:
    def test_json_report(self, client, db):
        exp = _mk_exp(db)
        r = client.get(f"/experiences/api/{exp.id}/report")
        assert r.status_code == 200
        rep = r.get_json()["data"]["report"]
        assert rep["meta"]["name"] == "Test XP"
        assert rep["meta"]["which"] == "draft"
        assert rep["counts"]["scenes"] == 3
        assert rep["flow"]["nodes"]

    def test_json_report_published(self, client, db):
        exp = _mk_exp(db)
        exp.published_definition = json.dumps(
            {"experience": {"id": exp.id, "entry_scene": "a"},
             "scenes": _defn()["scenes"]})
        exp.status, exp.version = "published", 2
        db.session.commit()
        r = client.get(f"/experiences/api/{exp.id}/report?which=published")
        assert r.get_json()["data"]["report"]["meta"]["which"] == "published"
        r2 = client.get(f"/experiences/api/{exp.id}/report?which=draft")
        assert r2.get_json()["data"]["report"]["meta"]["which"] == "draft"
        r3 = client.get(f"/experiences/api/{exp.id}/report")
        assert r3.get_json()["data"]["report"]["meta"]["which"] == "published"

    def test_report_pages(self, client, db):
        exp = _mk_exp(db)
        for t in ("storyboard", "script", "cuesheet"):
            for paper in ("letter", "a4"):
                for layout in ("standard", "annotated", "compact"):
                    r = client.get(
                        f"/experiences/{exp.id}/report?type={t}"
                        f"&paper={paper}&layout={layout}")
                    assert r.status_code == 200, (t, paper, layout)
                    body = r.get_data(as_text=True)
                    assert "Test XP" in body
        r = client.get(f"/experiences/{exp.id}/report?type=storyboard")
        assert "Experience Flow" in r.get_data(as_text=True)

    def test_report_bad_params_fallback(self, client, db):
        exp = _mk_exp(db)
        r = client.get(f"/experiences/{exp.id}/report?type=bogus"
                       "&paper=tabloid&layout=tiny&which=future")
        assert r.status_code == 200     # sanitized, not 400

    def test_report_404(self, client):
        assert client.get("/experiences/api/nope/report").status_code == 404
        assert client.get("/experiences/nope/report").status_code == 404

    def test_sequence_kind_404(self, client, db):
        from studio.models import Experience
        exp = Experience(name="Seq", kind="sequence")
        db.session.add(exp)
        db.session.commit()
        assert client.get(
            f"/experiences/{exp.id}/report").status_code == 404


# --------------------------------------- package export/import preserves

class TestPackagePreservation:
    def test_creative_metadata_survives_package(self, client, db):
        from shared.experience_package import analyze_package
        exp = _mk_exp(db)
        r = client.get(f"/experiences/api/{exp.id}/export")
        assert r.status_code == 200
        pkg = json.loads(r.get_data(as_text=True))
        sc = pkg["definition"]["scenes"][0]
        assert sc["synopsis"] == "Santa appears."
        assert sc["thumb_ts"] == 2.0
        rep = analyze_package(pkg)
        assert not rep["errors"]
        assert rep["definition"]["scenes"][0]["intent"] == "Wonder."
