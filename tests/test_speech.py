"""Speech Recognition Engine (v0.8) — offline ASR + voice activation.

Covers rule normalization/matching, provider lifecycle (simulated +
Vosk model discovery/failure), engine modes, playback/experience
inhibition + buffer reset, activation through the Director path
(including duplicate prevention, cooldowns, state restrictions,
confidence gating), the activation journal, /speech/* API contracts
and health reporting.
"""

import time

import pytest

from runtime.speech import (SpeechEngine, SimulatedSpeechProvider,
                            VoskProvider, make_speech_provider,
                            default_rules, grammar_phrases,
                            match_transcript, normalize_text,
                            validate_rule, validate_rules,
                            resolve_model_path)
from runtime.speech import providers as sp
from runtime.speech.engine import validate_speech_config
from tests.conftest import AUTH


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeEvents:
    """EventManager-shaped sink — collects (type, source, data)."""

    def __init__(self):
        self.events = []

    def log(self, etype, msg="", source="runtime", data=None, **kw):
        e = {"type": etype, "source": source, "data": data or {}}
        self.events.append(e)
        return e

    def types(self):
        return [e["type"] for e in self.events]


class FakePcmSource:
    """GIE capture provider stub — SpeechEngine taps on_pcm off it."""
    simulated = True

    def __init__(self):
        self.on_pcm = None

    def feed(self, chunk):
        if self.on_pcm:
            self.on_pcm(chunk)


def rule(**over):
    r = {"id": "r1", "name": "Rule One",
         "phrase": "open sesame", "experience_id": "exp-1"}
    r.update(over)
    c, errs = validate_rule(r)
    assert not errs, errs
    return c


def make_engine(clock=None, events=None, pcm=None, activation=None,
                state="dormant", cfg=None, rules=None, **kw):
    clock = clock or FakeClock()
    prov = SimulatedSpeechProvider({})
    eng = SpeechEngine(
        provider=prov,
        events_log=events,
        cfg={"enabled": True, "mode": "armed",
             "inhibit_during_playback": True,
             "inhibit_during_experience": True,
             "settle_ms": 800,
             "activation_cooldown_s": 10, **(cfg or {})},
        rules=rules,
        pcm_source=pcm,
        runtime_state=lambda: state[0] if isinstance(state, list) else state,
        request_activation=activation or (
            lambda exp, ctx: {"outcome": "activated",
                              "exec_id": "e-1"}),
        now=clock, auto_tick=False, **kw)
    return eng, prov, clock


# ---------------------------------------------------------------------------
# rules.py — normalization + matching (pure)
# ---------------------------------------------------------------------------

class TestNormalization:
    def test_case_punct_whitespace(self):
        assert normalize_text(
            "Mirror,  MIRROR — shining BRIGHT!") == \
            "mirror mirror shining bright"

    def test_empty_and_none(self):
        assert normalize_text("") == ""
        assert normalize_text(None) == ""

    def test_digits_kept(self):
        assert normalize_text("Scene 2, GO") == "scene 2 go"


class TestMatching:
    def test_exact_hit(self):
        r = rule(match="exact")
        m = match_transcript(r, "open sesame")
        assert m["matched"] and m["score"] == 1.0

    def test_exact_miss(self):
        r = rule(match="exact")
        m = match_transcript(r, "open sesame please")
        assert not m["matched"]

    def test_contains_word_boundary(self):
        r = rule(match="contains")
        assert match_transcript(r, "please open sesame now")["matched"]
        # substring inside another word must NOT match
        assert not match_transcript(r, "open sesamex")["matched"]

    def test_alternative_phrases(self):
        r = rule(phrases=["abracadabra"])
        assert match_transcript(r, "abracadabra")["matched"]

    def test_fuzzy_variation(self):
        r = rule(match="fuzzy", fuzzy_threshold=0.8,
                 phrase="bring us santa claus tonight")
        m = match_transcript(r, "bring us santa claus to night")
        assert m["matched"] and m["score"] >= 0.8

    def test_fuzzy_rejects_unrelated(self):
        r = rule(match="fuzzy", fuzzy_threshold=0.8)
        m = match_transcript(r, "what time is it outside")
        assert not m["matched"] and m["score"] < 0.8

    def test_empty_transcript_never_matches(self):
        m = match_transcript(rule(), "")
        assert not m["matched"] and m["score"] == 0.0


class TestRuleValidation:
    def test_missing_phrase_rejected(self):
        _c, errs = validate_rule({"id": "x", "experience_id": "e"})
        assert any("phrase" in e for e in errs)

    def test_missing_id_rejected(self):
        _c, errs = validate_rule({"phrase": "hi", "experience_id": "e"})
        assert any("id" in e for e in errs)

    def test_missing_experience_rejected(self):
        _c, errs = validate_rule({"id": "x", "phrase": "hi"})
        assert any("experience_id" in e for e in errs)

    def test_bad_strategy_defaults(self):
        c, errs = validate_rule({"id": "x", "phrase": "hi",
                                 "experience_id": "e",
                                 "match": "phonetic"})
        assert c["match"] == "exact" and errs

    def test_required_state_normalization(self):
        for rs, want in [(None, None), ("any", None),
                         ("DORMANT", ["dormant"]),
                         (["IDLE", "Greeting"], ["idle", "greeting"])]:
            c, _ = validate_rule({"id": "x", "phrase": "hi",
                                  "experience_id": "e",
                                  "required_state": rs})
            assert c["required_state"] == want

    def test_bounds_clamped(self):
        c, errs = validate_rule({"id": "x", "phrase": "hi",
                                 "experience_id": "e",
                                 "fuzzy_threshold": 1.4,
                                 "cooldown_s": -5})
        assert errs
        assert c["fuzzy_threshold"] == pytest.approx(0.8)
        assert c["cooldown_s"] == 0

    def test_validate_rules_dedup_and_drop(self):
        clean, errs = validate_rules([
            rule(), rule(),          # same id → duplicate
            {"id": "bad"},           # invalid → dropped
            rule(id="r2", phrase="second")])
        assert [r["id"] for r in clean] == ["r1", "r2"]
        assert any("duplicate" in e for e in errs)
        assert any("phrase" in e for e in errs)

    def test_grammar_phrases_enabled_only(self):
        rules = [rule(phrases=["alt one"]),
                 rule(id="r2", phrase="off rule", enabled=False)]
        gs = grammar_phrases(rules)
        assert gs == ["open sesame", "alt one"]

    def test_default_rules_shape(self):
        clean, errs = validate_rules(default_rules())
        assert not errs and len(clean) == 1
        assert clean[0]["id"] == "santa-summoning"
        assert clean[0]["experience_id"] == "onp-001"


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------

class TestProviders:
    def test_simulated_result_callbacks(self):
        p = SimulatedSpeechProvider({})
        got, errs = [], []
        p.on_result = lambda k, r: got.append((k, r))
        p.on_error = errs.append
        p.feed_partial("mirror mir")
        p.feed_final("mirror mirror", confidence=0.9)
        assert [k for k, _ in got] == ["partial", "final"]
        assert got[1][1]["confidence"] == 0.9
        p.inject_failure("boom")
        assert errs and errs[0]["error"] == "boom"

    def test_feed_pcm_counts_frames(self):
        p = SimulatedSpeechProvider({})
        p.feed_pcm(b"\x00" * 64)
        p.feed_pcm(b"\x00" * 64)
        assert p.status()["frames_in"] == 2

    def test_make_provider_auto_simulated_mic(self):
        p = make_speech_provider({"provider": "auto"},
                                 pcm_source=FakePcmSource())
        assert isinstance(p, SimulatedSpeechProvider)

    def test_make_provider_auto_physical_mic(self):
        src = FakePcmSource()
        src.simulated = False
        p = make_speech_provider({"provider": "auto"}, pcm_source=src)
        assert isinstance(p, VoskProvider)

    def test_make_provider_explicit(self):
        assert isinstance(make_speech_provider({"provider": "simulated"}),
                          SimulatedSpeechProvider)

    def test_vosk_missing_package(self, monkeypatch):
        monkeypatch.setattr(sp, "vosk_installed", lambda: False)
        p = VoskProvider({})
        res = p.open()
        assert res.get("available") is False or \
            p.status().get("last_error")
        assert p.status()["provider"] == "vosk"

    def test_model_discovery_and_resolution(self, tmp_path):
        mdir = tmp_path / "models"
        model = mdir / "vosk-model-small-en-us-0.15"
        (model / "am").mkdir(parents=True)
        (model / "am" / "final.mdl").write_text("x")
        found = sp.discover_models(str(mdir))
        assert found and found[0]["id"].endswith("0.15")
        assert resolve_model_path(
            {"models_dir": str(mdir)}) == str(model)
        assert resolve_model_path({"model_path": str(model)}) == \
            str(model)
        assert resolve_model_path(
            {"models_dir": str(tmp_path / "nope")}) is None


# ---------------------------------------------------------------------------
# engine — modes, intake, inhibition
# ---------------------------------------------------------------------------

class TestModesAndIntake:
    def test_pcm_tap_wired(self):
        src = FakePcmSource()
        eng, prov, _ = make_engine(pcm=src)
        assert src.on_pcm == eng.feed_pcm
        assert src.on_pcm.__self__ is eng
        src.feed(b"\x00" * 32)
        assert prov._frames_in == 1
        assert eng.status()["counters"]["frames"] == 1

    def test_disabled_mode_drops_frames(self):
        src = FakePcmSource()
        eng, prov, _ = make_engine(pcm=src, cfg={"mode": "disabled"})
        src.feed(b"\x00" * 32)
        assert prov._frames_in == 0
        assert eng.status()["counters"]["dropped_frames"] == 1

    def test_monitor_transcribes_never_activates(self):
        calls = []
        eng, prov, _ = make_engine(
            cfg={"mode": "monitor"},
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_final("open sesame")
        assert eng.status()["counters"]["finals"] == 1
        assert calls == []               # monitor is diagnostics only

    def test_set_mode_validation_and_events(self):
        ev = FakeEvents()
        eng, prov, _ = make_engine(events=ev)
        bad = eng.set_mode("sideways")
        assert bad.get("error")
        res = eng.set_mode("monitor")
        assert res["changed"] and res["previous"] == "armed"
        assert "speech.mode_changed" in ev.types()

    def test_update_config_validation(self):
        eng, _, _ = make_engine()
        res = eng.update_config({"settle_ms": 100})
        assert res["applied"]["settle_ms"] == 100
        res = eng.update_config({"provider": "bogus"})
        assert res.get("errors")


class TestActivation:
    def test_armed_final_activates(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule()],
            activation=lambda e, c: calls.append((e, c)) or
            {"outcome": "activated", "exec_id": "x9"})
        prov.feed_text("open sesame")
        assert calls and calls[0][0] == "exp-1"
        assert calls[0][1]["rule_id"] == "r1"
        st = eng.status()
        assert st["counters"]["activations"] == 1
        assert st["last_activation"]["rule_id"] == "r1"
        assert eng.journal()[0]["outcome"] == "activated"

    def test_partial_never_activates_by_default(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule()],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_partial("open sesame")
        assert calls == []
        assert eng.journal() == []

    def test_partial_can_activate_when_allowed(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule(allow_partial=True)],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_partial("open sesame")
        assert calls == ["exp-1"]

    def test_duplicate_activation_blocked_by_cooldown(self):
        calls = []
        eng, prov, clock = make_engine(
            rules=[rule()],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_final("open sesame")
        prov.feed_final("open sesame")   # still inside cooldown
        assert len(calls) == 1
        rej = eng.journal()[-1]
        assert rej["outcome"] == "rejected" and \
            rej["reason"] == "cooldown"

    def test_rearm_after_cooldown(self):
        calls = []
        eng, prov, clock = make_engine(
            cfg={"activation_cooldown_s": 5},
            rules=[rule(cooldown_s=5)],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_final("open sesame")
        clock.advance(6)
        prov.feed_final("open sesame")
        assert len(calls) == 2

    def test_required_state_restriction(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule(required_state=["dormant"])],
            state=["idle"],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_final("open sesame")
        assert calls == []
        assert eng.journal()[-1]["reason"] == "state:idle"

    def test_director_rejection_journaled(self):
        eng, prov, _ = make_engine(
            rules=[rule()],
            activation=lambda e, c:
            {"outcome": "rejected", "reason": "busy",
             "message": "experience running"})
        prov.feed_final("open sesame")
        j = eng.journal()[-1]
        assert j["outcome"] == "rejected" and j["reason"] == "busy"
        assert eng.status()["counters"]["rejections"] == 1

    def test_confidence_gate(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule(confidence_min=0.9)],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        prov.feed_final("open sesame", confidence=0.4)
        assert calls == []
        assert eng.journal()[-1]["reason"] == "confidence"

    def test_matched_event_then_activation(self):
        ev = FakeEvents()
        eng, prov, _ = make_engine(rules=[rule()], events=ev)
        prov.feed_final("open sesame")
        assert "speech.activation.matched" in ev.types()
        assert "speech.recognition.final" in ev.types()

    def test_error_event_published(self):
        ev = FakeEvents()
        eng, prov, _ = make_engine(events=ev)
        prov.inject_failure("pipeline exploded")
        assert "speech.recognition.error" in ev.types()


class TestInhibition:
    def _engine(self, **kw):
        calls = []
        kw.setdefault("activation",
                      lambda e, c: calls.append(e) or
                      {"outcome": "activated"})
        kw.setdefault("rules", [rule()])
        return (*make_engine(**kw), calls)

    def test_playback_inhibits(self):
        playing = [False]
        eng, prov, clock, calls = self._engine(
            playback_active=lambda: playing[0])
        eng.tick()
        assert not eng.status()["inhibited"]
        playing[0] = True
        eng.tick()
        st = eng.status()
        assert st["inhibited"] and \
            st["inhibition_reason"] == "playback_active"
        prov.feed_final("open sesame")
        assert calls == []
        assert eng.journal()[-1]["reason"].startswith("inhibited")

    def test_settling_window_then_rearm(self):
        playing = [False]
        eng, prov, clock, calls = self._engine(
            playback_active=lambda: playing[0])
        eng.tick()
        playing[0] = True
        eng.tick()
        playing[0] = False
        eng.tick()                       # edge → settle clock starts
        assert eng.status()["inhibition_reason"] == "settling"
        prov.feed_final("open sesame")
        assert calls == []
        clock.advance(1.0)               # settle_ms=800 elapsed
        eng.tick()
        assert not eng.status()["inhibited"]
        prov.feed_final("open sesame")
        assert calls == ["exp-1"]

    def test_notify_playback_event_starts_settling(self):
        eng, prov, clock, calls = self._engine()
        eng.tick()
        eng.notify_playback_event("ended")
        eng.tick()
        assert eng.status()["inhibition_reason"] == "settling"

    def test_experience_active_inhibits(self):
        eng, prov, clock, calls = self._engine(
            experience_active=lambda: True)
        eng.tick()
        assert eng.status()["inhibition_reason"] == \
            "experience_active"

    def test_inhibition_edge_resets_buffer(self):
        playing = [False]
        eng, prov, clock, calls = self._engine(
            playback_active=lambda: playing[0])
        eng.tick()
        resets0 = prov.resets
        playing[0] = True
        eng.tick()                       # inhibited edge → reset
        assert prov.resets > resets0
        playing[0] = False
        clock.advance(1.0)
        eng.tick()                       # resume edge → reset again
        assert prov.resets > resets0 + 1

    def test_maintenance_state_inhibits(self):
        eng, prov, clock, calls = self._engine(
            state=["MAINTENANCE"])
        eng.tick()
        assert eng.status()["inhibition_reason"] == "maintenance"

    def test_suspended_mode_inhibits(self):
        eng, prov, clock, calls = self._engine(
            cfg={"mode": "suspended"})
        eng.tick()
        assert eng.status()["inhibition_reason"] == \
            "operator_suspended"


class TestDiagnostics:
    def test_test_match_never_activates(self):
        calls = []
        eng, prov, _ = make_engine(
            rules=[rule()],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated"})
        res = eng.test_match("open sesame")
        assert res["matched"] and res["would_activate"]
        assert res["verdicts"][0]["eligible"]
        assert calls == []               # dry run — no Director call

    def test_test_match_reports_reasons(self):
        eng, prov, clock = make_engine(
            rules=[rule()], state=["idle"])
        eng.set_mode("monitor")
        res = eng.test_match("open sesame")
        assert res["matched"]
        assert not res["would_activate"]
        assert res["verdicts"][0]["reason"] == "mode:monitor"

    def test_grammar_pushed_when_armed(self):
        eng, prov, _ = make_engine(rules=[rule()])
        assert prov._grammar == ["open sesame"]
        eng.set_mode("monitor")
        assert prov._grammar is None
        eng.set_mode("armed")
        assert prov._grammar == ["open sesame"]

    def test_clear_and_journal_limits(self):
        eng, prov, _ = make_engine(rules=[rule()])
        prov.feed_final("open sesame")
        assert eng.journal()
        eng.clear_journal()
        assert eng.journal() == []
        eng.clear_transcripts()
        assert eng.status()["transcripts"] == []

    def test_journal_entry_shape(self):
        eng, prov, clock = make_engine(rules=[rule()])
        prov.feed_final("open sesame", confidence=0.85)
        e = eng.journal()[-1]
        for k in ("id", "ts", "outcome", "mode", "rule_id",
                  "experience_id", "normalized", "score",
                  "confidence"):
            assert k in e, f"journal entry missing {k}"
        assert e["confidence"] == 0.85

    def test_persist_cb_invoked(self):
        saved = []
        eng, prov, _ = make_engine(persist_cb=saved.append,
                                   rules=[rule()])
        eng.set_mode("monitor")
        assert saved and saved[-1]["mode"] == "monitor"
        eng.set_rules([rule()])
        assert saved[-1]["rules"]

    def test_validate_speech_config(self):
        clean, errs = validate_speech_config(
            {"mode": "bogus", "settle_ms": 99999})
        assert errs
        assert clean["mode"] == "armed"
        assert clean["settle_ms"] == 800


# ---------------------------------------------------------------------------
# runtime wiring + API contracts
# ---------------------------------------------------------------------------

class TestRuntimeWiring:
    def test_engine_attached_and_tapped(self, runtime_ctx):
        eng = runtime_ctx.speech
        assert eng is not None
        # shares the GIE capture provider — no second capture process
        assert runtime_ctx.interaction.provider.on_pcm.__self__ is eng
        st = eng.status()
        assert st["provider"]["provider"] == "simulated"  # sim mic

    def test_speech_registered_in_health(self, runtime_ctx):
        rec = runtime_ctx.health.record("speech")
        assert rec and rec["subsystem_type"] == "speech_recognition"
        assert rec["data_source"] in ("simulated", "unavailable")

    def test_speech_persistence_file(self, runtime_ctx):
        eng = runtime_ctx.speech
        eng.set_mode("monitor")
        f = runtime_ctx._speech_file
        assert f.exists()
        import json
        saved = json.loads(f.read_text())
        assert saved["mode"] == "monitor"


class TestSpeechAPI:
    def test_status(self, runtime_client):
        r = runtime_client.get("/api/v1/speech/status", headers=AUTH)
        assert r.status_code == 200
        spx = r.get_json()["data"]["speech"]
        assert spx["mode"] in ("disabled", "monitor", "armed",
                               "interaction", "suspended")
        assert spx["provider"]["simulated"]

    def test_unauthorized(self, runtime_client):
        r = runtime_client.get("/api/v1/speech/status")
        assert r.status_code == 401

    def test_mode_switch_and_validation(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/mode",
                                json={"mode": "monitor"}, headers=AUTH)
        assert r.status_code == 200
        assert r.get_json()["data"]["mode"] == "monitor"
        r = runtime_client.post("/api/v1/speech/mode",
                                json={"mode": "bogus"}, headers=AUTH)
        assert r.status_code == 400

    def test_test_endpoint_contract(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/test",
                                json={"text": "magic mirror bring us "
                                      "santa claus"}, headers=AUTH)
        assert r.status_code == 200
        d = r.get_json()["data"]
        assert d["normalized"].startswith("magic mirror")
        assert "verdicts" in d and isinstance(d["verdicts"], list)
        r = runtime_client.post("/api/v1/speech/test",
                                json={}, headers=AUTH)
        assert r.status_code == 400

    def test_simulate_and_journal(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/simulate",
                                json={"action": "text",
                                      "text": "unrelated words"},
                                headers=AUTH)
        assert r.status_code == 200
        r = runtime_client.post("/api/v1/speech/simulate",
                                json={"action": "text",
                                      "text": "magic mirror bring us "
                                      "santa claus"}, headers=AUTH)
        assert r.status_code == 200
        r = runtime_client.get("/api/v1/speech/journal", headers=AUTH)
        assert r.status_code == 200
        evs = r.get_json()["data"]["events"]
        # activation attempt journaled (activated or rejected with a
        # reason — depending on whether onp-001 exists in the fixture)
        assert any(e["rule_id"] == "santa-summoning" for e in evs)

    def test_rules_crud(self, runtime_client):
        r = runtime_client.get("/api/v1/speech/rules", headers=AUTH)
        assert r.status_code == 200
        rules = r.get_json()["data"]["rules"]
        assert any(x["id"] == "santa-summoning" for x in rules)
        # upsert
        r = runtime_client.post(
            "/api/v1/speech/rules",
            json={"rule": {"id": "test-rule", "phrase": "hello magic",
                           "experience_id": "exp-x", "enabled": True}},
            headers=AUTH)
        assert r.status_code == 200
        ids = [x["id"] for x in
               r.get_json()["data"]["rules"]]
        assert "test-rule" in ids
        # invalid rule rejected
        r = runtime_client.post(
            "/api/v1/speech/rules",
            json={"rule": {"id": "bad"}}, headers=AUTH)
        assert r.status_code == 400
        # delete
        r = runtime_client.delete("/api/v1/speech/rules/test-rule",
                                  headers=AUTH)
        assert r.status_code == 200
        assert r.get_json()["data"]["deleted"]

    def test_control_actions(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/control",
                                json={"action": "clear_journal"},
                                headers=AUTH)
        assert r.status_code == 200
        r = runtime_client.post("/api/v1/speech/control",
                                json={"action": "bogus"},
                                headers=AUTH)
        assert r.status_code == 400

    def test_models_endpoint(self, runtime_client):
        r = runtime_client.get("/api/v1/speech/models", headers=AUTH)
        assert r.status_code == 200
        d = r.get_json()["data"]
        assert "models" in d and "provider" in d


# ---------------------------------------------------------------------------
# experience sequencing (P1b — summoning history, selection, cooldown)
# ---------------------------------------------------------------------------

GROUP = {"id": "encounters",
         "members": ["exp-a", "exp-b", "exp-c"],
         "mode": "ordered", "cooldown_s": 30,
         "unavailable_experience_id": "exp-away",
         "unavailable_cooldown_s": 60}


def _group_engine(**kw):
    rules = [rule(id="summon", phrase="bring santa",
                  experience_id="exp-a", group=GROUP,
                  cooldown_s=0)]
    launched = []

    def activation(exp_id, ctx=None):
        launched.append((exp_id, dict(ctx or {})))
        return {"outcome": "activated",
                "exec_id": f"e-{len(launched)}"}

    eng, prov, clock = make_engine(
        cfg={"activation_cooldown_s": 0,
             "inhibit_during_experience": False},
        rules=rules, activation=activation, **kw)
    return eng, prov, clock, launched


def _complete(eng, exec_id, outcome="completed"):
    evt = {"completed": "experience_completed",
           "aborted": "experience_aborted",
           "faulted": "experience_faulted"}[outcome]
    eng.handle_exec_event(
        {"event_type": evt, "data": {"exec_id": exec_id}})


class TestGroupValidation:
    def test_group_spec_normalized(self):
        r = rule(group={"id": "g", "members": ["a", "b"],
                        "mode": "random", "cooldown_s": 10})
        assert r["group"]["mode"] == "random"
        assert r["group"]["members"] == ["a", "b"]
        assert r["group"]["cooldown_s"] == 10

    def test_group_requires_id_and_members(self):
        from runtime.speech.rules import validate_rule as vr
        _, errs = vr({"id": "x", "phrase": "hi",
                      "experience_id": "e", "group": {"id": "",
                                                      "members": []}})
        assert any("group" in e for e in errs)

    def test_group_mode_must_be_valid(self):
        from runtime.speech.rules import validate_rule as vr
        _, errs = vr({"id": "x", "phrase": "hi",
                      "experience_id": "e",
                      "group": {"id": "g", "members": ["a"],
                                "mode": "shuffle"}})
        assert any("group.mode" in e for e in errs)

    def test_no_group_unchanged(self):
        r = rule()
        assert r["group"] is None


class TestOrderedSequencing:
    def test_ordered_members_play_in_sequence(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-a"
        _complete(eng, "e-1")
        clock.advance(31)                    # past group cooldown
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-b"
        _complete(eng, "e-2")
        clock.advance(31)
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-c"

    def test_aborted_does_not_consume_member(self):
        """Failed/aborted/rejected execs must not silently consume a
        successful encounter — the same member stays next."""
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-a"
        _complete(eng, "e-1", "aborted")     # guest walked away
        clock.advance(1)
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-a"    # retried, not skipped

    def test_persistent_failure_advances_after_max_failures(self):
        """A member that keeps failing is recorded as 'failed' and the
        sequence proceeds — a broken experience can't wedge the group."""
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1", "faulted")
        clock.advance(1)
        prov.feed_final("bring santa")       # exp-a again (1st failure)
        _complete(eng, "e-2", "faulted")     # 2nd failure >= max_failures
        clock.advance(1)
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-b"    # sequence proceeded
        hist = eng.group_status()["encounters"]["history_detail"]
        assert hist[0]["outcome"] == "failed"
        assert hist[0]["exp_id"] == "exp-a"

    def test_no_overlapping_launches(self):
        """While an activation is in flight a second summons can't
        consume the sequence — in_flight rejection is explicit."""
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-a"
        # pending exec — still running, no terminal yet
        clock.advance(1)
        prov.feed_final("bring santa")
        assert len(launched) == 1
        st = eng.status()
        assert st["last_match"]["reason"] == "group_in_flight"


class TestCooldownAndUnavailability:
    def test_group_cooldown_routes_to_unavailable(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        clock.advance(5)                     # inside 30 s group cooldown
        prov.feed_final("bring santa")
        # theatrical unavailable experience launches instead
        assert launched[-1][0] == "exp-away"
        assert launched[-1][1]["theatrical"] is True
        assert launched[-1][1]["group_id"] == "encounters"

    def test_unavailable_guard_prevents_repeat_trigger(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        clock.advance(5)
        prov.feed_final("bring santa")       # theatrical once
        assert launched[-1][0] == "exp-away"
        _complete(eng, "e-2")                # theatrical exec completes
        clock.advance(5)
        prov.feed_final("bring santa")       # guard holds — rejected
        assert len(launched) == 2
        assert eng.status()["last_match"]["reason"] == "group_cooldown"
        clock.advance(60)                    # guard + cooldown expired —
        prov.feed_final("bring santa")       # sequence resumes normally
        assert launched[-1][0] == "exp-b"

    def test_exhausted_sequence_uses_unavailable(self):
        eng, prov, clock, launched = _group_engine()
        for i in range(3):
            prov.feed_final("bring santa")
            _complete(eng, f"e-{i + 1}")
            clock.advance(31)
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-away"
        assert launched[-1][1]["theatrical"] is True

    def test_exhausted_without_unavailable_rejects(self):
        g = dict(GROUP)
        g["unavailable_experience_id"] = None
        rules = [rule(id="summon", phrase="bring santa",
                      experience_id="exp-a", group=g, cooldown_s=0)]
        launched = []
        eng, prov, clock = make_engine(
            cfg={"activation_cooldown_s": 0,
                 "inhibit_during_experience": False},
            rules=rules,
            activation=lambda e, c: launched.append(e) or
            {"outcome": "activated", "exec_id": "x"})
        for i in range(3):
            prov.feed_final("bring santa")
            _complete(eng, "x")
            clock.advance(31)
        prov.feed_final("bring santa")
        assert launched.count == 3 or len(launched) == 3
        assert eng.status()["last_match"]["reason"] == \
            "group_sequence_complete"



class TestRandomMode:
    def test_random_never_immediate_repeat(self):
        import random as _r
        g = dict(GROUP)
        g.update({"mode": "random", "cooldown_s": 0,
                  "unavailable_experience_id": None})
        rules = [rule(id="summon", phrase="bring santa",
                      experience_id="exp-a", group=g, cooldown_s=0)]
        launched = []
        eng, prov, clock = make_engine(
            cfg={"activation_cooldown_s": 0,
                 "inhibit_during_experience": False},
            rules=rules, rng=_r.Random(7),
            activation=lambda e, c: launched.append((e, c)) or
            {"outcome": "activated",
             "exec_id": f"e-{len(launched)}"})
        for i in range(8):
            prov.feed_final("bring santa")
            _complete(eng, f"e-{i + 1}")
            clock.advance(1)
        assert all(launched[i][0] != launched[i + 1][0]
                   for i in range(len(launched) - 1))
        assert all(x in {"exp-a", "exp-b", "exp-c"}
                   for x, _ in launched)


class TestSequencerPersistence:
    def test_history_survives_restore(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        snap = eng._sequencer.snapshot()
        eng2, prov2, clock2, launched2 = _group_engine(
            groups_state=snap)
        clock2.advance(31)
        prov2.feed_final("bring santa")
        assert launched2[-1][0] == "exp-b"

    def test_reset_clears_history(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        eng.reset_group_history("encounters")
        clock.advance(1)
        prov.feed_final("bring santa")
        assert launched[-1][0] == "exp-a"

    def test_reset_all_groups(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        eng.reset_group_history()
        assert eng.group_status() == {}

    def test_persist_payload_includes_groups(self):
        saved = []
        eng, prov, clock, launched = _group_engine(
            persist_cb=saved.append)
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        assert saved and saved[-1]["groups"]["encounters"][
            "history"][0]["exp_id"] == "exp-a"


class TestGroupObservability:
    def test_selection_evidence_in_events(self):
        evs = FakeEvents()
        eng, prov, clock, launched = _group_engine(events=evs)
        prov.feed_final("bring santa")
        matched = [e for e in evs.events
                   if e["type"] == "speech.activation.matched"]
        assert matched
        g = matched[-1]["data"]["group"]
        assert g["group_id"] == "encounters"
        assert g["reason"] == "next_in_sequence"
        assert g["candidates"]
        assert "history" in g
        assert "cooldown_remaining_s" in g

    def test_rejected_activation_carries_group_reason(self):
        evs = FakeEvents()
        eng, prov, clock, launched = _group_engine(events=evs)
        prov.feed_final("bring santa")
        clock.advance(1)
        prov.feed_final("bring santa")
        rej = [e for e in evs.events
               if e["type"] == "speech.activation.rejected"]
        assert rej[-1]["data"]["reason"] == "group_in_flight"
        assert rej[-1]["data"]["group"]["group_id"] == "encounters"

    def test_status_exposes_group_state(self):
        eng, prov, clock, launched = _group_engine()
        prov.feed_final("bring santa")
        _complete(eng, "e-1")
        gs = eng.status()["groups"]["encounters"]
        assert gs["history"] == ["exp-a"]
        assert gs["cooldown_remaining_s"] > 0
