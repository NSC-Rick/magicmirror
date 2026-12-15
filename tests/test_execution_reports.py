"""Execution Run Reports — recorder, store, exports and director
instrumentation tests (v0.10 observability sprint)."""

import json
import time

import pytest

from runtime.event_manager import EventManager
from runtime.experience_director import ExperienceDirector, SimulatedSubsystem
from runtime.reporting import (
    ExecutionRecorder, ReportStore, REPORTING_DEFAULTS)
from shared.execution_report import (
    EXECUTION_REPORT_SCHEMA_VERSION, blank_report, events_csv,
    milestones, redact_transcripts, resource_summary, summary,
    validate_report)


# ------------------------------------------------------------------- helpers
def recorder(providers=None, store=None, **cfg):
    prov = {
        "device_id": lambda: "test-mirror",
        "character_id": lambda: "santa",
        "uptime": lambda: 42.0,
        "simulated": lambda: False,
        "config": lambda: {"effective": {}, "sources": {},
                           "overrides": []},
        "environment": lambda: {"host": {"platform": "test"}},
        "final_state": lambda eid=None: {"runtime_state": "DORMANT",
                                         "findings": []},
        "av": lambda: {"comp_ms": 250},
        "audio": lambda: {"instances": []},
        "definition": lambda eid: None,
        "assets": lambda dfn: [],
    }
    prov.update(providers or {})
    evts = EventManager(capacity=400)
    rec = ExecutionRecorder(
        store=store, config=dict(REPORTING_DEFAULTS, **cfg),
        providers=prov, events=evts)
    return rec, evts


def exec_events(evts, eid="e1", exp_id="exp1", outcome="completed",
                terminal="experience_completed", pre_terminal=None):
    """Emit a minimal directed-experience event sequence. The optional
    pre_terminal callable runs after scene_completed, before the exec
    terminal event — for mid-execution subsystem events."""
    evts.log("runtime_startup", "boot context")
    evts.log("experience_started", "started", source="director",
             data={"exec_id": eid, "exp_id": exp_id, "exp_name": "T",
                   "version": 1, "definition_hash": "sha256:x",
                   "trigger": {"kind": "api", "source": "test"}})
    evts.log("scene_entered", "s1", source="director",
             data={"exec_id": eid, "scene_id": "s1", "stage": "engagement"})
    evts.log("cue_started", "cue c1", source="director",
             correlation_id="corr:c1",
             data={"exec_id": eid, "scene_id": "s1", "cue_id": "c1",
                   "cue": "media.play", "attempt": 1})
    evts.log("cue_dispatched", "ack", source="director",
             correlation_id="corr:c1",
             data={"exec_id": eid, "cue_id": "c1", "ack": True})
    evts.log("cue_completed", "done", source="director",
             correlation_id="corr:c1",
             data={"exec_id": eid, "cue_id": "c1", "status": "completed"})
    evts.log("scene_completed", "s1 done", source="director",
             data={"exec_id": eid, "scene_id": "s1",
                   "duration_s": 3.0, "outcome": "completed"})
    if pre_terminal is not None:
        pre_terminal()
    evts.log(terminal, outcome, source="director",
             severity="warning" if outcome != "completed" else "info",
             data={"exec_id": eid, "outcome": outcome, "reason": "test"})


def drain(rec):
    rec._drain()


# ------------------------------------------------------------------- record
def test_successful_experience_report():
    rec, evts = recorder()
    exec_events(evts)
    drain(rec)
    rep = rec.get("e1")
    ex = rep["execution"]
    assert ex["type"] == "directed_experience"
    assert ex["outcome"] == "completed"
    assert ex["trigger"] == {"kind": "api", "source": "test"}
    assert ex["device_id"] == "test-mirror"
    assert ex["simulated"] is False
    assert rep["status"] == "completed"
    assert rep["schema_version"] == EXECUTION_REPORT_SCHEMA_VERSION
    # timeline assembled
    assert rep["timeline"]["scenes"][0]["scene_id"] == "s1"
    assert rep["timeline"]["scenes"][0]["outcome"] == "completed"
    cue = rep["timeline"]["cues"][0]
    assert cue["cue_id"] == "c1" and cue["ack"] is True
    assert cue["status"] == "completed"
    # journal scopes + ordering
    scopes = [e["scope"] for e in rep["events"]]
    assert "context" in scopes and "execution" in scopes
    monos = [e["elapsed_ms"] for e in rep["events"]]
    assert monos == sorted(monos)
    assert validate_report(rep) == []


def test_failed_and_aborted_outcomes():
    rec, evts = recorder()
    exec_events(evts, eid="f1", outcome="faulted",
                terminal="experience_faulted")
    exec_events(evts, eid="a1", outcome="aborted",
                terminal="experience_aborted")
    drain(rec)
    assert rec.get("f1")["execution"]["outcome"] == "faulted"
    assert rec.get("a1")["execution"]["outcome"] == "aborted"
    assert rec.get("a1")["execution"]["termination_reason"] == "test"


def test_manual_playback_report():
    rec, evts = recorder()
    evts.log("playback_started", "playing clip", source="media",
             data={"loop": False, "internal": False})
    evts.log("media.end_hold", "holding frame", source="media",
             data={"asset_name": "clip.mp4"})
    evts.log("playback_completed", "ended", source="media",
             data={"status": "ended"})
    drain(rec)
    rows = rec.list()
    assert rows[0]["type"] == "manual_playback"
    assert rows[0]["outcome"] == "completed"
    rep = rec.get(rows[0]["id"])
    assert [e["type"] for e in rep["media"]["events"]] == [
        "playback_started", "media.end_hold", "playback_completed"]


def test_internal_playback_opens_no_manual_record():
    """Director-owned plays are evidence INSIDE the exec record, not
    standalone manual-playback records."""
    rec, evts = recorder()
    exec_events(evts)
    drain(rec)
    assert len(rec.list()) == 1


def test_audio_playback_report():
    rec, evts = recorder()
    evts.log("audio_started", "clip on sound_effects", source="audio",
             data={"instance": "a01", "bus": "sound_effects",
                   "exec_id": None})
    evts.log("audio_completed", "done", source="audio",
             data={"instance": "a01", "bus": "sound_effects"})
    drain(rec)
    rows = [r for r in rec.list() if r["type"] == "audio_playback"]
    assert len(rows) == 1 and rows[0]["outcome"] == "completed"


def test_director_audio_stays_in_exec_record():
    rec, evts = recorder()
    exec_events(evts, pre_terminal=lambda: (
        evts.log("audio_started", "cue audio", source="audio",
                 data={"instance": "a02", "bus": "character_media",
                       "exec_id": "e1"}),
        evts.log("audio_completed", "done", source="audio",
                 data={"instance": "a02", "exec_id": "e1"})))
    drain(rec)
    assert len(rec.list()) == 1          # no standalone audio record
    rep = rec.get("e1")
    assert any(e["instance"] == "a02"
               for e in rep["audio"]["events"])


def test_interaction_test_report():
    rec, evts = recorder()
    evts.log("interaction.armed", "armed", source="interaction",
             data={"session": 3, "params": {},
                   "threshold_dbfs": -40.0, "ambient_dbfs": -55.0})
    evts.log("interaction.listening", "listening", source="interaction",
             data={"session": 3, "armed_to_listening_ms": 50})
    evts.log("interaction.timeout", "timeout", source="interaction",
             data={"session": 3, "reason": "no_response"})
    drain(rec)
    rep = rec.get("itx:3")
    assert rep["execution"]["type"] == "interaction_test"
    assert rep["execution"]["outcome"] == "timed_out"
    sess = rep["interaction"]["sessions"][0]
    assert sess["outcome"] == "timeout"
    assert sess["threshold_dbfs"] == -40.0


def test_voice_activation_report():
    rec, evts = recorder()
    evts.log("speech.activation.matched", "wake phrase", source="speech",
             data={"rule_id": "wake", "text": "hello santa",
                   "normalized": "hello santa", "score": 0.91,
                   "confidence": 0.9})
    drain(rec)
    rows = [r for r in rec.list() if r["type"] == "voice_activation"]
    assert len(rows) == 1 and rows[0]["outcome"] == "completed"


def test_speech_classification_evidence():
    rec, evts = recorder()
    def itx():
        evts.log("interaction.armed", "armed", source="interaction",
                 data={"exec_id": "e1", "session": 9,
                       "threshold_dbfs": -40.0})
        evts.log("speech.interaction.matched", "yes", source="speech",
                 data={"exec_id": "e1", "session": 9, "text": "yes",
                       "normalized": "yes", "category": "affirmative",
                       "score": 0.9})
        evts.log("speech.interaction.unmatched", "maybe", source="speech",
                 data={"exec_id": "e1", "session": 9, "text": "maybe",
                       "normalized": "maybe", "reason": "ambiguous",
                       "candidates": [{"category": "affirmative"},
                                      {"category": "negative"}]})
        evts.log("interaction.classified", "classified",
                 source="interaction",
                 data={"exec_id": "e1", "session": 9,
                       "category": "affirmative"})
    exec_events(evts, pre_terminal=itx)
    drain(rec)
    rep = rec.get("e1")
    sess = rep["interaction"]["sessions"][0]
    assert sess["category"] == "affirmative"
    assert sess["outcome"] == "classified"
    attempts = rep["speech"]["attempts"]
    assert attempts[0]["category"] == "affirmative"
    assert attempts[1]["reason"] == "ambiguous"


def test_decision_trace_recorded():
    rec, evts = recorder()
    exec_events(evts, pre_terminal=lambda: evts.log(
        "transition_evaluated", "event go", source="director",
        severity="debug",
        data={"exec_id": "e1", "event": "go", "scene_id": "s1",
              "candidates": [{"to_scene": "s2", "event": "go",
                              "condition_met": True,
                              "selected": True}],
              "selected": "s2", "director_state": "engagement"}))
    drain(rec)
    rep = rec.get("e1")
    assert rep["decisions"][0]["selected"] == "s2"
    assert rep["decisions"][0]["candidates"][0]["selected"] is True


def test_speech_session_restoration_evidence():
    rec, evts = recorder()
    def sess_events():
        evts.log("speech.interaction.session_started", "begin",
                 source="speech",
                 data={"exec_id": "e1", "session": 5, "from": "armed"})
        evts.log("speech.interaction.session_ended", "end",
                 source="speech",
                 data={"exec_id": "e1", "session": 5,
                       "reason": "classified",
                       "restored_mode": "armed"})
    exec_events(evts, pre_terminal=sess_events)
    drain(rec)
    rep = rec.get("e1")
    s = rep["speech"]["session"]
    assert s["restore_mode"] == "armed"
    assert s["restored_mode"] == "armed"


def test_journal_cap_drops_reported():
    rec, evts = recorder(max_events_per_exec=5)
    exec_events(evts)
    drain(rec)
    rep = rec.get("e1")
    assert len(rep["events"]) <= 8
    assert rep["telemetry"]["events_dropped"] > 0
    assert any("dropped" in w for w in rep["warnings"])


# ------------------------------------------------------------------- store
def test_store_persist_and_reload(tmp_path):
    store = ReportStore(str(tmp_path), max_reports=10)
    rec, evts = recorder(store=store)
    exec_events(evts)
    drain(rec)
    rep = store.get("e1")
    assert rep["execution"]["outcome"] == "completed"
    assert rep["execution"]["run_id"] == "R0001"
    assert (tmp_path / "reports" / "e1.json").exists()
    assert not (tmp_path / "reports" / "e1.open.json").exists()
    rows = store.list()
    assert rows[0]["id"] == "e1"


def test_store_open_partial_and_recovery(tmp_path):
    """A crash mid-execution must leave a recoverable partial —
    recover() finalizes it as interrupted with captured evidence."""
    store = ReportStore(str(tmp_path))
    rec, evts = recorder(store=store)
    evts.log("experience_started", "started", source="director",
             data={"exec_id": "crash1", "exp_id": "exp1",
                   "trigger": {"kind": "auto"}})
    drain(rec)                                  # flush partial
    partial = tmp_path / "reports" / "crash1.open.json"
    assert partial.exists()
    # simulate process death — a NEW store instance recovers orphans
    store2 = ReportStore(str(tmp_path))
    recovered = store2.recover()
    assert "crash1" in recovered
    rep = store2.get("crash1")
    assert rep["status"] == "interrupted"
    assert rep["execution"]["outcome"] == "interrupted"
    assert rep["telemetry"]["recovered"] is True
    assert any("interrupted" in w for w in rep["warnings"])


def test_store_eviction_bound(tmp_path):
    store = ReportStore(str(tmp_path), max_reports=3)
    rec, evts = recorder(store=store)
    for i in range(5):
        exec_events(evts, eid=f"e{i}")
    drain(rec)
    finals = list((tmp_path / "reports").glob("e*.json"))
    assert len(finals) <= 3
    rows = store.list()
    assert len(rows) <= 3
    # newest retained
    assert rows[0]["id"] == "e4"


def test_store_annotate(tmp_path):
    store = ReportStore(str(tmp_path))
    rec, evts = recorder(store=store)
    exec_events(evts)
    drain(rec)
    rep = store.annotate("e1", {
        "acceptance": "passed", "observed_behavior": "lip sync ok",
        "recording_reference": "IMG_0001.mp4"})
    assert rep["observations"][-1]["acceptance"] == "passed"
    assert rep["recording"]["reference"] == "IMG_0001.mp4"
    rep2 = store.get("e1")
    assert rep2["observations"][-1]["acceptance"] == "passed"
    rows = store.list()
    assert rows[0]["acceptance"] == "passed"


def test_report_delete(tmp_path):
    store = ReportStore(str(tmp_path))
    rec, evts = recorder(store=store)
    exec_events(evts)
    drain(rec)
    assert rec.delete("e1") is True
    assert store.get("e1") is None


# ------------------------------------------------------------------- exports
def test_csv_and_pdf_export_consistency():
    rec, evts = recorder()
    exec_events(evts)
    drain(rec)
    rep = rec.get("e1")
    csv_text = events_csv(rep)
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("seq,ts,elapsed_ms")
    assert len(lines) == len(rep["events"]) + 1
    from shared.report_pdf import report_pdf_bytes
    pdf = report_pdf_bytes(rep)
    assert pdf.startswith(b"%PDF")
    assert b"Run Report" in pdf


def test_milestones_anchor_video():
    rec, evts = recorder()
    exec_events(evts)
    drain(rec)
    ms = milestones(rec.get("e1"))
    labels = [m["label"] for m in ms]
    assert "experience started" in labels
    assert "experience completed" in labels
    assert ms == sorted(ms, key=lambda m: m["elapsed_ms"])


def test_transcript_privacy_modes():
    rep = blank_report("x", "R0001", "directed_experience")
    rep["speech"]["attempts"].append(
        {"text": "yes santa", "normalized": "yes santa"})
    rep["events"].append({"type": "speech.interaction.matched",
                          "ts": "t", "data": {"text": "yes santa"}})
    rep["privacy"]["transcript_mode"] = "redacted"
    red = redact_transcripts(rep)
    assert red["speech"]["attempts"][0]["text"] == "<9 chars>"
    assert rep["speech"]["attempts"][0]["text"] == "yes santa"  # orig safe
    rep["privacy"]["transcript_mode"] = "none"
    none = redact_transcripts(rep)
    assert none["speech"]["attempts"][0]["text"] is None


def test_schema_validation():
    rep = blank_report("x", "R0001", "bogus_type")
    errs = validate_report(rep)
    assert any("bogus_type" in e for e in errs)
    rep = blank_report("x", "R0001", "rehearsal")
    rep["execution"]["outcome"] = "completed"
    rep["status"] = "completed"
    assert validate_report(rep) == []


def test_resource_summary_supported_flag():
    s = resource_summary([{"cpu_percent": 10, "memory_percent": None,
                           "cpu_temp_c": 50.0},
                          {"cpu_percent": 20, "memory_percent": None,
                           "cpu_temp_c": 60.0}])
    assert s["cpu_percent"]["min"] == 10
    assert s["cpu_percent"]["max"] == 20
    assert s["memory_percent"]["supported"] is False


def test_summary_row():
    rep = blank_report("x", "R0007", "manual_playback")
    rep["execution"]["outcome"] = "completed"
    rep["status"] = "completed"
    s = summary(rep)
    assert s["run_id"] == "R0007"
    assert s["acceptance"] == "not_reviewed"


# ------------------------------------------------------------ director trace
class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


def _director():
    clk = _Clock()
    subs = {n: SimulatedSubsystem(n) for n in
            ("media", "lighting", "audio", "voice", "physical")}
    for s in subs.values():
        s.set_clock(clk)
    evts = EventManager(capacity=400)
    d = ExperienceDirector(subs, evts, now=clk, device_id="t",
                           rng_seed=1, auto_thread=False)
    return d, clk, evts


def _defn():
    return {
        "experience": {"id": "exp1", "name": "T", "version": 1,
                       "entry_scene": "s1",
                       "activation": {"auto": False}},
        "scenes": [
            {"id": "s1", "stage": "engagement", "completion": "manual",
             "cues": [],
             "transitions": [{"event": "go", "to_scene": "s2"}]},
            {"id": "s2", "stage": "departure",
             "completion": "all_cues_done",
             "cues": [{"id": "c9", "type": "media.black"}],
             "transitions": []},
        ]}


def test_director_transition_evaluated_event():
    d, clk, evts = _director()
    d.deploy(_defn())
    d.start("exp1")
    d.handle_event({"type": "go", "source": "test", "data": {}})
    rows = [e for e in evts.list(200)
            if e["event_type"] == "transition_evaluated"]
    assert rows
    last = rows[-1]["data"]
    assert last["event"] == "go"
    assert last["selected"] == "s2"
    assert last["candidates"][0]["selected"] is True


def test_director_no_candidate_trace():
    """An event with zero matching transitions is still recorded — the
    'why didn't yes do anything' evidence."""
    d, clk, evts = _director()
    d.deploy(_defn())
    d.start("exp1")
    d.handle_event({"type": "unheard", "source": "test", "data": {}})
    rows = [e for e in evts.list(200)
            if e["event_type"] == "transition_evaluated"]
    last = rows[-1]["data"]
    assert last["event"] == "unheard"
    assert last["candidates"] == []
    assert last["selected"] is None


def test_director_duplicate_event_rejected_log():
    d, clk, evts = _director()
    d.deploy(_defn())
    d.start("exp1")
    evt = {"type": "noise", "source": "t", "id": "dup1", "data": {}}
    d.handle_event(evt)
    d.handle_event(evt)
    rows = [e for e in evts.list(200)
            if e["event_type"] == "event_rejected"]
    assert rows[0]["data"]["reason"] == "duplicate"


def test_director_started_payload():
    d, clk, evts = _director()
    d.deploy(_defn())
    d.start("exp1", trigger={"kind": "api", "source": "x"})
    row = [e for e in evts.list(200)
           if e["event_type"] == "experience_started"][0]
    assert row["data"]["exec_id"]
    assert row["data"]["exp_id"] == "exp1"
    assert row["data"]["definition_hash"].startswith("sha256:")
    assert row["data"]["trigger"]["kind"] == "api"


def test_cue_correlation_ids():
    d, clk, evts = _director()
    dfn = _defn()
    dfn["scenes"][0]["cues"] = [{"id": "cq", "type": "media.play",
                                 "params": {"asset_id": "a1"}}]
    d.deploy(dfn)
    d.start("exp1")
    rows = [e for e in evts.list(200)
            if e["event_type"] in ("cue_started", "cue_dispatched",
                                   "cue_completed")]
    assert rows
    for r in rows:
        assert r["data"]["cue_id"] == "cq"
        assert r["correlation_id"].endswith(":cq")
    ack = [r for r in rows if r["event_type"] == "cue_dispatched"][0]
    assert ack["data"]["ack"] is True


# ------------------------------------------------------------------- P5
def test_embedded_audio_never_spawns_orphan_record():
    """Media-embedded audio is playback evidence, not a standalone
    audio_playback execution (spec: no duplicate internal records)."""
    rec, evts = recorder()
    evts.log("audio_started", "embedded", source="audio",
             data={"instance": "a05", "bus": "character_media",
                   "embedded": True, "exec_id": None, "loop": False})
    evts.log("playback_started", "playing clip", source="media",
             data={"loop": False, "internal": False})
    evts.log("audio_completed", "done", source="audio",
             data={"instance": "a05", "embedded": True})
    evts.log("playback_completed", "ended", source="media",
             data={"status": "ended"})
    drain(rec)
    rows = rec.list()
    assert len(rows) == 1 and rows[0]["type"] == "manual_playback"
    rep = rec.get(rows[0]["id"])
    types = [e["type"] for e in rep["events"]]
    assert "audio_completed" in types          # owned evidence
    assert "audio_started" in types            # pre-context backfill
    assert any(e["instance"] == "a05"
               for e in rep["audio"]["events"])


def test_exec_owned_embedded_audio_joins_exec_record():
    rec, evts = recorder()
    exec_events(evts, pre_terminal=lambda: (
        evts.log("audio_started", "embedded", source="audio",
                 data={"instance": "a06", "bus": "character_media",
                       "embedded": True, "exec_id": "e1"}),
        evts.log("audio_completed", "done", source="audio",
                 data={"instance": "a06", "embedded": True,
                       "exec_id": "e1"})))
    drain(rec)
    assert len(rec.list()) == 1
    rep = rec.get("e1")
    assert any(e["instance"] == "a06"
               for e in rep["audio"]["events"])


def test_studio_provenance_filled_when_provided():
    rec, evts = recorder(providers={
        "studio_build": lambda: {"name": "magic-mirror-studio",
                                 "version": "9.9.9",
                                 "git_commit": "abc123",
                                 "git_dirty": False}})
    exec_events(evts)
    drain(rec)
    st = rec.get("e1")["provenance"]["studio"]
    assert st["version"] == "9.9.9" and st["git_commit"] == "abc123"


def test_mixer_stats_delta_attribution():
    """Persistent mixer counters are attributed per-execution via a
    start/end pair — history stays out of the exec share."""
    calls = {"n": 0}

    def mstats():
        calls["n"] += 1
        return {"src_underruns": calls["n"] * 3,
                "sink_underruns": 0, "frames": calls["n"] * 100}

    rec, evts = recorder(providers={
        "audio": lambda: {"instances": [], "mixer": {"stats": mstats(),
                                                   "history": []}},
        "mixer_stats": mstats})
    exec_events(evts)
    drain(rec)
    au = rec.get("e1")["audio"]
    # calls: close-time audio snapshot(#1->3), init mstats start(#2->6),
    # mstats end(#3->9) — start precedes end even for a record finalized
    # before its deferred init ran
    assert au["mixer_stats_delta"]["src_underruns"] == 3
    assert au["mixer_stats_delta"]["frames"] == 100


def test_verified_cleanup_snapshot():
    """final_state is the at-termination truth; final_state_verified is
    taken after the grace delay and reconciles findings."""
    states = iter([
        {"runtime_state": "DORMANT",
         "interaction": {"state": "listening"},
         "findings": ["interaction session still active (listening)"]},
        {"runtime_state": "DORMANT",
         "interaction": {"state": "idle"},
         "findings": []}])
    rec, evts = recorder(
        providers={"final_state": lambda *a: next(states)},
        verify_delay_s=0.01)
    exec_events(evts)
    drain(rec)                                # finalize — snapshot 1
    import time as _t
    _t.sleep(0.05)
    drain(rec)                                # post-context — snapshot 2
    rep = rec.get("e1")
    assert rep["final_state"]["findings"] == [
        "interaction session still active (listening)"]
    assert rep["final_state_verified"]["findings"] == []
    assert rep["cleanup"]["resolved"] == [
        "interaction session still active (listening)"]
    assert rep["cleanup"]["persistent"] == []


def test_config_applied_overlay_discrepancy():
    """Runtime-applied values win over the config-file view and the
    disagreement is recorded, not hidden."""
    from types import SimpleNamespace
    from runtime.reporting import config_snapshot
    ctx = SimpleNamespace()
    ctx.config = SimpleNamespace(
        to_safe_dict=lambda: {"volume": 60,
                              "interaction": {"end_silence_ms": 1500},
                              "audio": {"av_sync_ms": 0}},
        _yaml_raw={"volume": 60, "interaction": {"end_silence_ms": 1500}},
        _yaml_path="/etc/mm.yaml", _env_used=[])
    ctx._audio_file = ctx._interaction_file = None
    ctx._speech_file = ctx._display_file = None
    ctx.audio = SimpleNamespace(
        master={"volume": 83, "muted": False},
        _media_effective=lambda: 95, av_sync_ms=250)
    ctx.interaction = SimpleNamespace(status=lambda: {
        "config": {"end_silence_ms": 1000},
        "provider": {"threshold_dbfs": -39.8, "sensitivity": 61,
                     "ambient_dbfs": -48.9}})
    ctx.speech = None
    snap = config_snapshot(ctx)
    assert snap["effective"]["volume"] == 83
    assert snap["effective"]["audio"]["av_sync_ms"] == 250
    assert snap["effective"]["interaction"]["end_silence_ms"] == 1000
    keys = {d["key"] for d in snap["discrepancies"]}
    assert {"volume", "audio.av_sync_ms",
            "interaction.end_silence_ms"} <= keys
    src = {o["key"]: o["source"] for o in snap["overrides"]}
    assert src["volume"] == "runtime_applied"
    assert snap["applied"]["media_effective_volume"] == 95
    assert snap["interaction_readback"]["threshold_dbfs"] == -39.8


def test_backend_advisory_started_is_not_a_second_exec():
    """_on_player_event + play_media both log playback_started for ONE
    play — a single-surface device can never run two concurrent manual
    playbacks, so only one record opens."""
    rec, evts = recorder()
    evts.log("playback_started", "playing", source="media",
             data={"gen": 7, "status": "active", "loop": False})
    evts.log("playback_started", "playing clip", source="runtime",
             data={"loop": False, "internal": False, "gen": 7})
    evts.log("playback_completed", "ended", source="media",
             data={"gen": 7})
    drain(rec)
    rows = rec.list()
    assert len(rows) == 1
    assert rows[0]["type"] == "manual_playback"


def test_speech_session_ended_reconciles_post_close():
    """R0075–R0077: session_ended lands after the exec terminal event
    — ended_ms/restored_mode must still reconcile into the finalized
    record via the post-close context tail."""
    rec, evts = recorder()
    def pre():
        evts.log("speech.interaction.session_started", "sess",
                 source="speech",
                 data={"exec_id": "e1", "session": 3,
                       "from": "armed", "spec": {}})
    exec_events(evts, pre_terminal=pre)
    evts.log("speech.interaction.session_ended", "ended",
             source="speech",
             data={"exec_id": "e1", "session": 3,
                   "reason": "session_unrecognized",
                   "restored_mode": "armed"})
    drain(rec)
    drain(rec)
    rep = rec.get("e1")
    s = rep["speech"]["session"]
    assert s["ended_ms"] is not None
    assert s["restored_mode"] == "armed"
    assert s["reason"] == "session_unrecognized"


def test_open_departure_scene_reconciled_at_termination():
    """A scene that never emits scene_completed (departure/dormant)
    reads as open_at_termination, not a dropped transition."""
    rec, evts = recorder()
    def pre():
        evts.log("scene_entered", "dormant", source="director",
                 data={"exec_id": "e1", "scene_id": "dormant"})
    exec_events(evts, pre_terminal=pre)
    drain(rec)
    rep = rec.get("e1")
    sc = {s["scene_id"]: s for s in rep["timeline"]["scenes"]}
    assert sc["s1"]["outcome"] == "completed"
    assert sc["dormant"]["outcome"] == "open_at_termination"


def test_media_identity_mismatch_warns_and_records_transition():
    """R0073–R0077: all five defective runs reported zero warnings —
    a persisted requested-vs-observed mismatch must surface."""
    rec, evts = recorder()
    def pre():
        evts.log("media.identity_mismatch", "mismatch",
                 source="media",
                 data={"exec_id": "e1", "expected_item": 1,
                       "observed_item": 0, "mismatch_ms": 1600})
    exec_events(evts, pre_terminal=pre)
    drain(rec)
    rep = rec.get("e1")
    assert any("identity mismatch" in w for w in rep["warnings"])
    tr = rep["media"]["item_transitions"]
    assert tr and tr[-1]["expected_item"] == 1
    assert tr[-1]["observed_item"] == 0


# ------------------------------------------------ exec isolation (P2b) ---
def test_post_context_foreign_exec_events_do_not_mutate_structured():
    """R0093–R0096: a later execution's events landing inside the
    post-close context window journaled as context but ALSO mutated
    this record's structured timeline. Owned-only collection now."""
    rec, evts = recorder()
    exec_events(evts, eid="e1")
    # e2's lifecycle events arrive after e1's terminal — context window
    evts.log("experience_started", "e2 started", source="director",
             data={"exec_id": "e2", "exp_id": "exp1", "exp_name": "T",
                   "version": 1, "trigger": {"kind": "api"}})
    evts.log("scene_entered", "e2 scene", source="director",
             data={"exec_id": "e2", "scene_id": "e2s1"})
    evts.log("cue_started", "e2 cue", source="director",
             data={"exec_id": "e2", "cue_id": "e2c1",
                   "cue": "media.play"})
    evts.log("experience_completed", "e2 done", source="director",
             data={"exec_id": "e2", "outcome": "completed"})
    drain(rec)
    drain(rec)
    rep = rec.get("e1")
    # e1's structured timeline still contains only ITS scene/cue
    assert [s["scene_id"] for s in rep["timeline"]["scenes"]] == ["s1"]
    assert [c["cue_id"] for c in rep["timeline"]["cues"]] == ["c1"]
    # e2's events DO appear in e1's journal — as flagged context
    e2_ctx = [e for e in rep["events"]
              if e.get("foreign_execution") == "e2"]
    assert e2_ctx
    assert all(e["scope"] == "context" for e in e2_ctx)


def test_close_time_av_snapshot_not_later_execs_instance():
    """R0096: the finalized A/V snapshot reflected an audio instance
    armed by the NEXT execution — close-time snapshots must capture
    this execution's tail state, taken before heavy init probes."""
    snaps = iter([
        {"instances": [{"id": "a96", "exec_id": "e1"}]},
        {"instances": [{"id": "a97", "exec_id": "e2"}]},
    ])
    rec, evts = recorder(
        providers={
            "audio": lambda: next(snaps),
            # heavy env probe runs after the close snapshot — simulates
            # the init cost that previously delayed snapshot capture
            "environment": lambda: {"slow": True}})
    exec_events(evts, eid="e1")
    drain(rec)
    rep = rec.get("e1")
    # first audio snapshot (taken at finalize start) — e1's instance
    assert rep["audio"]["snapshot"]["instances"][0]["id"] == "a96"


def test_manual_playback_ignores_directed_exec_media_events():
    """A manual playback record must not own playback_*/media.* events
    carrying a directed execution's exec_id."""
    rec, evts = recorder()
    evts.log("playback_started", "manual", source="media",
             data={"gen": 1, "status": "active", "loop": False})
    evts.log("playback_started", "exec play", source="media",
             data={"gen": 2, "status": "active", "exec_id": "e9"})
    evts.log("media.item_transitions", "exec item", source="media",
             data={"exec_id": "e9", "item_index": 0})
    evts.log("playback_completed", "manual done", source="media",
             data={"gen": 1})
    drain(rec)
    rows = rec.list()
    assert len(rows) == 1
    rep = rec.get(rows[0]["id"])
    # the exec-owned events journaled as context, flagged foreign
    foreign = [e for e in rep["events"]
               if e.get("foreign_execution") == "e9"]
    assert foreign
    # and none landed in structured media transitions
    assert not any(t.get("item_index") == 0
                   for t in rep["media"]["item_transitions"])
    # no execution-scope journal rows claimed e9's events
    assert not any(e["scope"] == "execution" and
                   (e.get("data") or {}).get("exec_id") == "e9"
                   for e in rep["events"])


# -------------------------------------------- final-state completeness ---
def test_final_state_provider_receives_exec_id_and_populates():
    """Empty final_state in R0092–R0097 was a signature bug: the
    provider was zero-arg while the recorder passed exec_id — the
    TypeError was swallowed and every report finalized empty."""
    seen = []

    def fs(eid=None):
        seen.append(eid)
        return {"runtime_state": "DORMANT", "findings": [],
                "director": {"state": "idle"}}

    rec, evts = recorder(providers={"final_state": fs})
    exec_events(evts)
    drain(rec)
    rep = rec.get("e1")
    assert rep["final_state"]["runtime_state"] == "DORMANT"
    assert rep["final_state"]["director"]["state"] == "idle"
    assert "e1" in seen


def test_final_state_unavailable_is_explicit_not_empty():
    """A missing/failed final_state snapshot must read as unavailable
    evidence — never silently masquerade as verified clean."""
    rec, evts = recorder(providers={"final_state": lambda eid=None: None})
    exec_events(evts)
    drain(rec)
    rep = rec.get("e1")
    assert rep["final_state"]["available"] is False
    assert rep["final_state"]["findings"]
    assert any("final-state snapshot unavailable" in w
               for w in rep["warnings"])


def test_calibration_recorded_in_report():
    """P1a Run Report fields: start/complete, prev+resulting ambient,
    sample quality, threshold, rejection reason, retries, persistence
    outcome, mode restoration."""
    rec, evts = recorder()
    def pre():
        evts.log("interaction.calibration_started", "cal start",
                 source="interaction",
                 data={"exec_id": "e1", "calibration_id": 1,
                       "observe_s": 3.0, "timeout_s": 20.0,
                       "attempts_planned": 3,
                       "prev_ambient_dbfs": -60.0})
        evts.log("interaction.calibration_retry", "retry",
                 source="interaction",
                 data={"exec_id": "e1", "calibration_id": 1,
                       "attempt": 2, "reject_reason":
                       "speech_or_noise_detected", "samples": 41,
                       "peak_dbfs": -22.0, "contaminated_ms": 300})
        evts.log("interaction.calibration_completed", "cal done",
                 source="interaction",
                 data={"exec_id": "e1", "calibration_id": 1,
                       "outcome": "completed",
                       "ambient_dbfs": -55.2,
                       "prev_ambient_dbfs": -60.0,
                       "threshold_dbfs": -44.9, "margin_db": 10.3,
                       "attempts": 2, "persisted": True,
                       "speech_restored_mode": "armed",
                       "samples": 57, "observed_ms": 3000,
                       "suppressed_ms": 450, "peak_dbfs": -48.0,
                       "spread_db": 4.2, "contaminated_ms": 0})
    exec_events(evts, pre_terminal=pre)
    drain(rec)
    rep = rec.get("e1")
    cal = rep["calibration"]
    assert cal["outcome"] == "completed"
    assert cal["prev_ambient_dbfs"] == -60.0
    assert cal["ambient_dbfs"] == -55.2
    assert cal["threshold_dbfs"] == -44.9
    assert cal["persisted"] is True
    assert cal["speech_restored_mode"] == "armed"
    assert cal["attempts"][-1]["reject_reason"] == \
        "speech_or_noise_detected"
    assert cal["quality"]["samples"] == 57
    assert cal["quality"]["suppressed_ms"] == 450
    assert validate_report(rep) == []


def test_exec_window_queue_maxima_attribution():
    """P1C counter integrity — queue_max_ms_exec reads the
    close-time mixer stats' *_win fields (exec window), NOT the
    lifetime maxima; and the recorder zeroes the window at init."""
    resets = {"n": 0}

    def _reset():
        resets["n"] += 1

    stats = {"pipe_queue_ms": 120.0, "pipe_queue_max_ms": 4800.0,
             "pipe_queue_max_ms_win": 88.0, "alsa_delay_ms": 40.1,
             "alsa_delay_max_ms": 900.0, "alsa_delay_max_ms_win": 51.2}
    rec, evts = recorder(providers={
        "audio": lambda: {"instances": [],
                          "mixer": {"stats": dict(stats),
                                    "history": []}},
        "mixer_stats": lambda: dict(stats),
        "mixer_window_reset": _reset})
    exec_events(evts)
    drain(rec)
    au = rec.get("e1")["audio"]
    assert au["queue_max_ms_exec"] == 88.0
    assert au["alsa_delay_max_ms_exec"] == 51.2
    # lifetime maxima remain in the stats snapshot — distinct evidence
    assert au["snapshot"]["mixer"]["stats"]["pipe_queue_max_ms"] == 4800.0
    assert resets["n"] == 1       # window zeroed once at record init


def test_exec_window_queue_maxima_absent_is_none():
    """No mixer backend (simulated) → honest None, not a fabricated 0."""
    rec, evts = recorder()
    exec_events(evts)
    drain(rec)
    au = rec.get("e1")["audio"]
    assert au["queue_max_ms_exec"] is None
    assert au["alsa_delay_max_ms_exec"] is None
