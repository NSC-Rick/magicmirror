"""Interactive Response Branching (interaction contract 1.1) —

scene-scoped speech classification: interaction.arm/await carry a
`responses` spec; the speech engine's reserved 'interaction' mode
recognizes against the session's category grammar; the GIE owns the
single terminal outcome (classified / unrecognized / timeout); the
Director branches via interaction_category conditions.

Deterministic: both engines run with auto_tick=False and injected
clocks; SimulatedMicProvider.feed drives VAD frames and
SimulatedSpeechProvider.feed_final injects transcripts.
"""

from types import SimpleNamespace

import pytest

from runtime.interaction import (InteractionEngine, SimulatedMicProvider,
                                 validate_interaction_config)
from runtime.speech import SpeechEngine, SimulatedSpeechProvider
from runtime.subsystems import InteractionSubsystem
from runtime.experience_director import (ExperienceDirector,
                                         SimulatedSubsystem)
from shared.experience_contract import (validate_definition,
                                        validate_responses_spec)


SPEC = {
    "match": "contains",
    "confidence_min": 0.5,
    "timeout_s": 10,
    "categories": {
        "affirmative": ["yes", "yep", "yeah", "i have", "of course"],
        "negative": ["no", "nope", "not really", "i haven't",
                     "i have not"],
    },
}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class Events:
    def __init__(self):
        self.events = []

    def log(self, etype, msg="", source="runtime", data=None, **kw):
        e = {"type": etype, "source": source, "data": data or {}}
        self.events.append(e)
        return e

    def types(self):
        return [e["type"] for e in self.events]


def mk_gie(events=None, playback=None, clock=None, cfg=None):
    evs = []
    eng = InteractionEngine(
        provider=SimulatedMicProvider({}),
        on_director_event=lambda e: evs.append(e),
        events_log=events,
        playback_active=playback or (lambda: False),
        now=clock or Clock(), auto_tick=False, cfg=cfg or {})
    eng.provider._stop.set()
    return eng, evs


def mk_speech(events=None, playback=None, experience=None, rules=None,
              clock=None, state="dormant", activation=None):
    eng = SpeechEngine(
        provider=SimulatedSpeechProvider({}),
        events_log=events,
        cfg={"enabled": True, "mode": "armed", "settle_ms": 800},
        rules=rules,
        playback_active=playback or (lambda: False),
        experience_active=experience or (lambda: True),
        runtime_state=lambda: state,
        request_activation=activation or (
            lambda exp_id, ctx=None: {"outcome": "activated",
                                      "exec_id": "e-1"}),
        now=clock or Clock(), auto_tick=False)
    return eng, eng.provider


def _speech_frames(eng, n=8):
    for _ in range(n):
        eng.provider.feed(-30.0)


def _silent_frames(eng, n=4):
    for _ in range(n):
        eng.provider.feed(-80.0)


# ---------------------------------------------------------------------------
# contract — responses spec validation
# ---------------------------------------------------------------------------

class TestResponsesSpec:
    def test_valid_spec(self):
        clean, errs = validate_responses_spec(SPEC)
        assert errs == []
        assert clean["categories"]["affirmative"][0] == "yes"
        assert clean["match"] == "contains"
        assert clean["confidence_min"] == 0.5
        assert clean["timeout_s"] == 10

    def test_defaults(self):
        clean, errs = validate_responses_spec(
            {"categories": {"yes": ["yeah"]}})
        assert errs == []
        assert clean["match"] == "contains"
        assert clean["confidence_min"] is None
        assert clean["timeout_s"] is None

    def test_rejects_bad_shapes(self):
        for bad in (["not", "a", "dict"], {"categories": {}},
                    {"categories": {"x": []}},
                    {"categories": {"x": "yes"}},
                    {"categories": {"x": ["y"]}, "match": "phonetic"},
                    {"categories": {"x": ["y"]}, "confidence_min": 2},
                    {"categories": {"x": ["y"]}, "timeout_s": 0.1}):
            clean, errs = validate_responses_spec(bad)
            assert errs, bad

    def test_definition_validation(self):
        def _defn(responses):
            return {"experience": {"id": "e1", "entry_scene": "s"},
                    "scenes": [{"id": "s", "cues": [
                        {"id": "a", "type": "interaction.arm",
                         "params": {"responses": responses}}]}]}
        res = validate_definition(_defn(SPEC))
        assert res["errors"] == []
        res = validate_definition(_defn({"categories": {}}))
        assert any("categories" in e for e in res["errors"])
        res = validate_definition(_defn({"categories": {"a": ["x"]},
                                         "match": "bogus"}))
        assert any("match" in e for e in res["errors"])

    def test_condition_fields_and_events_in_contract(self):
        from shared.experience_contract import (CONDITION_FIELDS,
                                                EVENT_TYPES)
        for f in ("interaction_category", "interaction_text",
                  "interaction_confidence"):
            assert f in CONDITION_FIELDS
        for e in ("interaction.classified", "interaction.unrecognized"):
            assert e in EVENT_TYPES


# ---------------------------------------------------------------------------
# GIE — classify sessions
# ---------------------------------------------------------------------------

class TestClassifySession:
    def test_arm_with_responses_enters_classify_session(self):
        eng, evs = mk_gie()
        r = eng.arm({"responses": SPEC, "exec_id": "e-1"})
        eng.tick()
        assert eng.state == "listening"
        assert eng._session_spec is not None
        assert evs[0]["type"] == "interaction.armed"
        assert evs[0]["data"]["exec_id"] == "e-1"

    def test_eos_recycles_instead_of_completing(self):
        """An utterance in a classify session does not end the window —
        the guest may still be answering."""
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        assert eng.state == "end_of_speech_candidate"
        eng._eos_at -= 2.0              # past end_silence_ms
        eng.tick()
        assert eng.state == "listening"     # recycled, not complete
        assert eng._heard_speech is True
        types = [e["type"] for e in evs]
        assert "interaction.speech_ended" in types
        assert "interaction.response_complete" not in types

    def test_classify_terminal_once(self):
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        eng.queue_classify("affirmative", {"text": "yes"})
        eng.tick()
        assert eng.result == "response_complete"
        assert eng.category == "affirmative"
        types = [e["type"] for e in evs]
        assert types.count("interaction.classified") == 1
        ev = next(e for e in evs if e["type"] == "interaction.classified")
        assert ev["data"]["category"] == "affirmative"
        # a second classification is ignored — one terminal outcome
        assert eng.classify("negative")["classified"] is False
        eng.queue_classify("negative")
        eng.tick()
        assert types.count("interaction.classified") == 1
        assert eng.category == "affirmative"

    def test_stale_session_classify_rejected(self):
        eng, _ = mk_gie()
        eng.arm({"responses": SPEC})
        r = eng.classify("affirmative", session=eng.session + 99)
        assert r["classified"] is False and r["reason"] == "stale_session"
        assert eng.state != "response_complete"

    def test_silence_timeout_is_no_response(self):
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.result == "timeout"
        types = [e["type"] for e in evs]
        assert "interaction.timeout" in types
        assert "interaction.unrecognized" not in types

    def test_heard_but_unmatched_is_unrecognized(self):
        """Speech was heard but never classified — a distinct terminal
        from silence even when both route to the same scene."""
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()                       # EOS → back to listening
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.result == "unrecognized"
        types = [e["type"] for e in evs]
        assert "interaction.unrecognized" in types
        assert "interaction.timeout" not in types

    def test_session_timeout_override(self):
        spec = dict(SPEC, timeout_s=4)
        eng, evs = mk_gie()
        eng.arm({"responses": spec})
        eng.tick()
        eng._listen_at -= 5.0            # past 4s session window,
        eng.tick()                       # under the 10s default
        assert eng.result == "timeout"

    def test_response_window_applies_during_speech(self):
        """R0001: repeated speech activity must not postpone the
        response window to max_duration — an unclassified utterance
        in flight at the deadline is 'unrecognized'."""
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)           # qualified utterance in flight
        assert eng.state == "speech_active"
        eng._listen_at -= 11.0           # window elapsed mid-utterance
        eng.tick()
        assert eng.result == "unrecognized"
        types = [e["type"] for e in evs]
        assert "interaction.unrecognized" in types
        assert "interaction.timeout" not in types

    def test_response_window_applies_in_eos_state(self):
        eng, evs = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)              # EOS candidate, silence not
        assert eng.state == "end_of_speech_candidate"   # elapsed yet
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.result == "unrecognized"

    def test_detection_session_window_still_listening_only(self):
        """Non-classify sessions keep the narrower rule — an in-flight
        utterance completes via end_silence; the response window only
        elapses while listening."""
        eng, evs = mk_gie()
        eng.arm()
        eng.tick()
        _speech_frames(eng, 8)
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.state == "speech_active"   # not cut off mid-speech
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()
        assert eng.result == "response_complete"

    def test_detection_only_sessions_unchanged(self):
        """Backward compat: arm without responses behaves exactly as
        before — EOS completes the session."""
        eng, evs = mk_gie()
        eng.arm()
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()
        assert eng.result == "response_complete"
        types = [e["type"] for e in evs]
        assert "interaction.response_complete" in types
        assert "interaction.unrecognized" not in types

    def test_on_terminal_hook_fires_once(self):
        eng, _ = mk_gie()
        calls = []
        eng.on_terminal = lambda state, session: calls.append(
            (state, session))
        eng.arm({"responses": SPEC})
        eng.tick()
        eng.cancel("test")
        eng.cancel("test")
        assert calls == [("cancelled", eng.session)]


class TestUnmatchedEvidence:
    """R0076/R0077 — incidental acoustic activity vs a qualified,
    completed-but-unmatched utterance must be distinguishable, and an
    optional grace-based early fallback cuts the dead-air window."""

    def test_unmatched_final_emits_utterance_evidence(self):
        ev = Events()
        eng, _ = mk_gie(events=ev)
        eng.arm({"responses": SPEC})
        eng.tick()
        eng.queue_unmatched({"reason": "no_match", "text": "halloween",
                             "confidence": 0.8})
        eng.tick()
        assert eng.state == "listening"          # window stays open
        um = [e for e in ev.events
              if e["type"] == "interaction.unmatched_utterance"]
        assert um and um[0]["data"]["reason"] == "no_match"
        assert um[0]["data"]["text"] == "halloween"
        assert um[0]["data"]["confidence"] == 0.8

    def test_stale_session_unmatched_ignored(self):
        ev = Events()
        eng, _ = mk_gie(events=ev)
        eng.arm({"responses": SPEC})
        eng.tick()
        eng.queue_unmatched({"reason": "no_match"},
                            session=eng.session + 99)
        eng.tick()
        assert eng._unmatched_at is None
        assert not any(e["type"] == "interaction.unmatched_utterance"
                       for e in ev.events)

    def test_speech_evidence_on_unrecognized(self):
        """R0076 — blips plus one qualified utterance: the outcome
        data separates raw acoustic activity from qualified speech."""
        ev = Events()
        eng, _ = mk_gie(events=ev)
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 2)
        _silent_frames(eng, 1)              # blip → bridge window
        eng._eos_at -= 0.5                  # bridge expires → discard
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)                 # qualified utterance → EOS
        eng._eos_at -= 2.0
        eng.tick()                          # EOS → recycle
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.result == "unrecognized"
        un = next(e for e in ev.events
                  if e["type"] == "interaction.unrecognized")
        d = un["data"]
        assert d["reason"] == "no_category_match"
        assert d["speech_starts"] == 2
        assert d["qualified_utterances"] == 1
        assert d["discarded_starts"] == 1
        assert d["peak_dbfs"] == -30.0
        assert d["total_speech_ms"] == 500

    def test_silence_timeout_evidence_is_empty(self):
        ev = Events()
        eng, _ = mk_gie(events=ev)
        eng.arm({"responses": SPEC})
        eng.tick()
        eng._listen_at -= 11.0
        eng.tick()
        assert eng.result == "timeout"
        to = next(e for e in ev.events
                  if e["type"] == "interaction.timeout")
        assert to["data"]["reason"] == "no_response"
        assert to["data"]["speech_starts"] == 0
        assert to["data"]["qualified_utterances"] == 0

    def test_unmatched_grace_disabled_by_default(self):
        """Default config preserves the bounded full window — no
        early fallback without explicit opt-in."""
        eng, _ = mk_gie()
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()
        eng.queue_unmatched({"reason": "no_match"})
        eng.tick()
        eng._listen_at -= 9.0               # inside the window still
        eng.tick()
        assert eng.state == "listening"
        eng._listen_at -= 2.0               # window elapsed → normal
        eng.tick()                          # deadline decides
        assert eng.result == "unrecognized"
        assert eng.status()["speech_evidence"]["qualified_utterances"] \
            == 1

    def test_unmatched_grace_fires_early(self):
        ev = Events()
        clock = Clock()
        eng, _ = mk_gie(events=ev, clock=clock,
                        cfg={"unmatched_grace_s": 2.0})
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()                          # EOS → listening
        eng.queue_unmatched({"reason": "no_match", "text": "always"})
        eng.tick()
        clock.advance(1.0)
        eng.tick()
        assert eng.state == "listening"     # grace still open
        clock.advance(1.5)
        eng.tick()                          # 2.5 s > 2.0 s grace
        assert eng.result == "unrecognized"
        un = next(e for e in ev.events
                  if e["type"] == "interaction.unrecognized")
        assert un["data"]["reason"] == "unmatched_utterance"
        assert un["data"]["grace_s"] == 2.0

    def test_unmatched_grace_waits_for_speech(self):
        """A guest still talking is never cut off — the early finish
        only fires while quiescent."""
        clock = Clock()
        eng, _ = mk_gie(clock=clock,
                        cfg={"unmatched_grace_s": 2.0})
        eng.arm({"responses": SPEC})
        eng.tick()
        _speech_frames(eng, 8)
        _silent_frames(eng)
        eng._eos_at -= 2.0
        eng.tick()
        eng.queue_unmatched({"reason": "no_match"})
        eng.tick()
        _speech_frames(eng, 4)              # new utterance in flight
        clock.advance(3.0)                  # grace elapsed mid-speech
        eng.tick()
        assert eng.state == "speech_active" # not cut off
        _silent_frames(eng, 1)              # blip ends → bridge window
        clock.advance(0.4)                  # bridge expires → discard
        eng.tick()                          # → listening → grace fires
        assert eng.result == "unrecognized"

    def test_classify_wins_over_pending_unmatched(self):
        clock = Clock()
        eng, _ = mk_gie(clock=clock,
                        cfg={"unmatched_grace_s": 2.0})
        eng.arm({"responses": SPEC})
        eng.tick()
        eng.queue_unmatched({"reason": "no_match"})
        clock.advance(3.0)
        eng.queue_classify("affirmative", {"text": "yes"})
        eng.tick()
        assert eng.result == "response_complete"
        assert eng.category == "affirmative"

    def test_unmatched_grace_config_validation(self):
        clean, errs = validate_interaction_config(
            {"unmatched_grace_s": 2.5})
        assert errs == []
        assert clean["unmatched_grace_s"] == 2.5
        clean, errs = validate_interaction_config(
            {"unmatched_grace_s": 60, "response_timeout_s": 10})
        assert any("unmatched_grace_s" in e for e in errs)


# ---------------------------------------------------------------------------
# speech engine — interaction mode
# ---------------------------------------------------------------------------

class TestInteractionMode:
    def test_begin_sets_mode_grammar_and_event(self):
        ev = Events()
        eng, prov = mk_speech(events=ev)
        r = eng.begin_interaction(SPEC, session=3, exec_id="e-1",
                                listening=lambda: True)
        assert r["started"] and eng.mode == "interaction"
        assert prov._grammar is not None
        for ph in ("yes", "i have", "i have not", "nope"):
            assert ph in prov._grammar
        assert "speech.interaction.session_started" in ev.types()

    def test_frames_flow_during_experience_but_gated(self):
        """Interaction mode ignores experience/playback inhibition but
        only accepts frames while the session's window is open — the
        character's dialogue tail can't reach the recognizer."""
        listening = [False]
        eng, prov = mk_speech(experience=lambda: True,
                              playback=lambda: True)
        eng.begin_interaction(SPEC, listening=lambda: listening[0])
        eng.tick()
        eng.feed_pcm(b"\x00" * 32)
        assert prov._frames_in == 0          # window closed → dropped
        listening[0] = True
        eng.feed_pcm(b"\x00" * 32)
        assert prov._frames_in == 1          # window open → flows

    def test_match_reports_and_callbacks(self):
        ev = Events()
        eng, prov = mk_speech(events=ev)
        got = []
        eng.begin_interaction(
            SPEC, session=7, listening=lambda: True,
            on_classify=lambda s, c, m: got.append((s, c, m)))
        prov.feed_final("yeah of course", confidence=0.9)
        assert got and got[0][0] == 7
        assert got[0][1] == "affirmative"
        assert "speech.interaction.matched" in ev.types()

    def test_unmatched_keeps_listening(self):
        ev = Events()
        eng, prov = mk_speech(events=ev)
        got = []
        eng.begin_interaction(
            SPEC, listening=lambda: True,
            on_classify=lambda s, c, m: got.append(c))
        prov.feed_final("the weather is lovely", confidence=0.9)
        assert got == []
        um = [e for e in ev.events
              if e["type"] == "speech.interaction.unmatched"]
        assert um and um[0]["data"]["reason"] == "no_match"

    def test_on_unmatched_callback_fires(self):
        """R0077 plumbing: a completed-but-unmatched final notifies the
        session owner so the GIE can record the evidence (and apply a
        configured early-fallback grace)."""
        eng, prov = mk_speech()
        got = []
        eng.begin_interaction(
            SPEC, listening=lambda: True,
            on_unmatched=lambda s, m: got.append(m))
        prov.feed_final("halloween", confidence=0.8)
        assert got and got[0]["reason"] == "no_match"
        assert got[0]["text"] == "halloween"
        assert got[0]["confidence"] == 0.8

    def test_negation_longest_phrase_wins(self):
        """'I have not' must not land in the affirmative 'i have'
        branch — the longer negative phrase outranks it."""
        ev = Events()
        eng, prov = mk_speech(events=ev)
        got = []
        eng.begin_interaction(
            SPEC, listening=lambda: True,
            on_classify=lambda s, c, m: got.append(c))
        prov.feed_final("i have not", confidence=0.9)
        assert got == ["negative"]
        prov.feed_final("i haven't", confidence=0.9)
        assert got == ["negative", "negative"]
        prov.feed_final("i have", confidence=0.9)
        assert got[-1] == "affirmative"

    def test_ambiguous_tie_classifies_nothing(self):
        ev = Events()
        eng, prov = mk_speech(events=ev)
        got = []
        spec = {"match": "contains",
                "categories": {"a": ["same words"],
                               "b": ["same words"]}}
        eng.begin_interaction(
            spec, listening=lambda: True,
            on_classify=lambda s, c, m: got.append(c))
        prov.feed_final("same words", confidence=0.9)
        assert got == []
        um = [e for e in ev.events
              if e["type"] == "speech.interaction.unmatched"]
        assert um and um[0]["data"]["reason"] == "ambiguous"

    def test_low_confidence_classifies_nothing(self):
        ev = Events()
        eng, prov = mk_speech(events=ev)
        got = []
        eng.begin_interaction(
            SPEC, listening=lambda: True,
            on_classify=lambda s, c, m: got.append(c))
        prov.feed_final("yes", confidence=0.2)
        assert got == []
        um = [e for e in ev.events
              if e["type"] == "speech.interaction.unmatched"]
        assert um and um[0]["data"]["reason"] == "confidence"

    def test_global_rules_cannot_fire_in_interaction(self):
        calls = []
        eng, prov = mk_speech(
            rules=[{"id": "r1", "phrase": "yes",
                    "experience_id": "exp-1"}],
            activation=lambda e, c: calls.append(e) or
            {"outcome": "activated", "exec_id": "z"})
        eng.begin_interaction(SPEC, listening=lambda: True)
        prov.feed_final("yes", confidence=0.9)
        assert calls == []

    def test_end_restores_mode_grammar_and_activation(self):
        ev = Events()
        calls = []
        eng, prov = mk_speech(events=ev, experience=lambda: False,
                              activation=lambda e, c: calls.append(e)
                              or {"outcome": "activated",
                                  "exec_id": "z"})
        eng.begin_interaction(SPEC, listening=lambda: True)
        assert prov._grammar is not None
        r = eng.end_interaction("test")
        assert r["ended"] and eng.mode == "armed"
        assert prov._grammar == [
            "mirror mirror shining bright bring us santa claus "
            "tonight",
            "magic mirror bring us santa claus"]
        assert "speech.interaction.session_ended" in ev.types()
        prov.feed_final("magic mirror bring us santa claus",
                        confidence=0.9)
        assert calls == ["onp-001"]          # global activation back

    def test_operator_mode_change_ends_session(self):
        eng, prov = mk_speech()
        eng.begin_interaction(SPEC, listening=lambda: True)
        eng.set_mode("suspended")
        assert eng._isession is None
        assert eng.mode == "suspended"

    def test_begin_when_disabled_or_suspended_refused(self):
        eng, _ = mk_speech()
        eng.set_mode("suspended")
        r = eng.begin_interaction(SPEC)
        assert r["started"] is False
        eng.set_mode("armed")
        eng._cfg["enabled"] = False
        r = eng.begin_interaction(SPEC)
        assert r["started"] is False

    def test_settling_still_inhibits_in_interaction(self):
        """The post-playback settle window still suppresses the
        character's dialogue tail inside an interaction."""
        eng, prov = mk_speech()
        eng.begin_interaction(SPEC, listening=lambda: True)
        eng.notify_playback_event("ended")     # clip just stopped
        eng.tick()
        assert eng._inhibited and \
            eng._inhibition_reason == "settling"
        eng.feed_pcm(b"\x00" * 32)
        assert prov._frames_in == 0


# ---------------------------------------------------------------------------
# subsystem + director — three-branch choreography
# ---------------------------------------------------------------------------

def _verdict_defn():
    """Compiled-shape three-branch definition (onp-002 choreography)."""
    return {
        "experience": {
            "id": "onp-002", "name": "Verdict",
            "entry_scene": "question",
            "activation": {"auto": False},
            "capabilities_required": ["interaction"]},
        "scenes": [
            {"id": "question", "completion": "all_cues_done",
             "next": "listen",
             "cues": [{"id": "q", "type": "media.play",
                       "params": {"sim_duration_ms": 100}}],
             "transitions": [{"event": "playback_completed",
                              "to_scene": "listen"}]},
            {"id": "listen", "completion": "manual",
             "cues": [
                 {"id": "l_arm", "type": "interaction.arm",
                  "params": {"responses": SPEC}},
                 {"id": "l_await", "type": "interaction.await",
                  "completion": {"type": "adapter"}}],
             "transitions": [
                 {"event": "interaction.classified",
                  "condition": {"field": "interaction_category",
                                "op": "eq", "value": "affirmative"},
                  "to_scene": "respond_yes"},
                 {"event": "interaction.classified",
                  "condition": {"field": "interaction_category",
                                "op": "eq", "value": "negative"},
                  "to_scene": "respond_no"},
                 {"event": "interaction.unrecognized",
                  "to_scene": "respond_unsure"},
                 {"event": "interaction.timeout",
                  "to_scene": "respond_unsure"}],
             "timeout_s": 60, "timeout_behavior": "departure"},
            {"id": "respond_yes", "completion": "manual",
             "cues": [], "transitions": []},
            {"id": "respond_no", "completion": "manual",
             "cues": [], "transitions": []},
            {"id": "respond_unsure", "completion": "manual",
             "cues": [], "transitions": []}]}


class TestEndToEnd:
    def _rig(self):
        clock = Clock()
        events = Events()
        gie, _ = mk_gie(events=events, clock=clock)
        speech, sprov = mk_speech(events=events, clock=clock)
        ctx = SimpleNamespace(interaction=gie, speech=speech)
        sub = InteractionSubsystem(ctx)
        subs = {"interaction": sub,
                "media": SimulatedSubsystem("media"),
                "audio": SimulatedSubsystem("audio")}
        d = ExperienceDirector(subs, events, now=clock,
                               auto_thread=False)
        # production wiring: the GIE emits terminal events straight into
        # the director's ingest (main.py does the same via enqueue)
        gie._director_event = d.handle_event
        d.deploy(_verdict_defn())
        return d, gie, speech, sprov, sub, events, clock

    def _to_listen(self, d, gie):
        d.start("onp-002")
        # the simulated media cue completes instantly; all_cues_done +
        # next lands the exec in the listen scene within start()
        assert d._exec["scene_id"] == "listen"
        gie.tick()
        assert gie.state == "listening"

    def test_affirmative_branch(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        assert speech.mode == "interaction"
        sprov.feed_final("yes of course", confidence=0.9)
        gie.tick()                          # drain classify inbox
        assert d._exec["scene_id"] == "respond_yes"
        assert gie.category == "affirmative"
        assert speech.mode == "armed"       # activation restored
        types = events.types()
        assert "interaction.classified" in types
        assert "speech.interaction.session_ended" in types

    def test_negative_branch(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        sprov.feed_final("no not really", confidence=0.9)
        gie.tick()
        assert d._exec["scene_id"] == "respond_no"
        assert gie.category == "negative"

    def test_silence_routes_to_fallback(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        gie._listen_at -= 11.0              # past the 10 s window
        gie.tick()
        assert d._exec["scene_id"] == "respond_unsure"
        types = events.types()
        assert "interaction.timeout" in types
        assert "interaction.unrecognized" not in types

    def test_unheard_speech_routes_same_but_logs_distinct(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        _speech_frames(gie, 8)              # guest says something…
        _silent_frames(gie)
        gie._eos_at -= 2.0
        gie.tick()                          # EOS → recycle
        sprov.feed_final("flibberty gibbet", confidence=0.9)
        gie.tick()
        assert gie.state == "listening"     # unmatched ≠ terminal
        gie._listen_at -= 11.0
        gie.tick()
        assert d._exec["scene_id"] == "respond_unsure"
        types = events.types()
        assert "interaction.unrecognized" in types
        assert "interaction.timeout" not in types

    def test_unmatched_final_reaches_interaction(self):
        """R0077 wiring: the unmatched final flows recognizer → GIE
        and lands as observable evidence while the window stays open."""
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        _speech_frames(gie, 8)
        _silent_frames(gie)
        gie._eos_at -= 2.0
        gie.tick()
        sprov.feed_final("halloween", confidence=0.8)
        gie.tick()
        assert gie.state == "listening"
        types = events.types()
        assert "speech.interaction.unmatched" in types
        assert "interaction.unmatched_utterance" in types
        assert gie._unmatched_at is not None

    def test_abort_restores_global_activation(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        d.abort("operator")
        assert gie.result == "cancelled"
        assert speech._isession is None
        assert speech.mode == "armed"
        assert "speech.interaction.session_ended" in events.types()

    def test_duplicate_and_stale_events_ignored(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        sprov.feed_final("yes", confidence=0.9)
        gie.tick()
        first = d._exec["scene_id"]
        sprov.feed_final("no", confidence=0.9)   # post-terminal final
        gie.tick()
        assert d._exec["scene_id"] == first  # scene didn't re-branch
        types = events.types()
        assert types.count("interaction.classified") == 1

    def test_successive_runs_are_independent(self):
        d, gie, speech, sprov, sub, events, clock = self._rig()
        self._to_listen(d, gie)
        sprov.feed_final("yes", confidence=0.9)
        gie.tick()
        assert d._exec["scene_id"] == "respond_yes"
        d.abort("done")
        # second run: same choreography, clean session state (the sim
        # media cue completes instantly, so it lands in listen again)
        d.handle_event({"type": "experience_requested",
                        "data": {"experience_id": "onp-002"}})
        assert d._exec["scene_id"] == "listen"
        gie.tick()
        assert gie.state == "listening"
        assert gie.category is None
        sprov.feed_final("nope", confidence=0.9)
        gie.tick()
        assert d._exec["scene_id"] == "respond_no"
        assert gie.category == "negative"

    def test_speech_unavailable_session_still_terminates(self):
        """If the speech engine refused the session (e.g. suspended),
        the classify session degrades to window-bounded detection —
        unmatched speech ends in unrecognized, never hangs."""
        clock = Clock()
        events = Events()
        gie, _ = mk_gie(events=events, clock=clock)
        speech, _ = mk_speech(events=events, clock=clock)
        speech.set_mode("suspended")
        ctx = SimpleNamespace(interaction=gie, speech=speech)
        sub = InteractionSubsystem(ctx)
        subs = {"interaction": sub, "media": SimulatedSubsystem("media")}
        d = ExperienceDirector(subs, events, now=clock,
                               auto_thread=False)
        gie._director_event = d.handle_event
        d.deploy(_verdict_defn())
        d.start("onp-002")
        d.handle_event({"type": "playback_completed", "data": {}})
        gie.tick()
        _speech_frames(gie, 8)
        _silent_frames(gie)
        gie._eos_at -= 2.0
        gie.tick()
        gie._listen_at -= 11.0
        gie.tick()
        assert gie.result == "unrecognized"
        assert d._exec["scene_id"] == "respond_unsure"
