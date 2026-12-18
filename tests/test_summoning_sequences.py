"""Summoning Sequences (Christmas MVP) — standalone sequence entities
referenced by voice activation rules via sequence_id.

Covers: spec validation, rule association, ordered progression,
exactly-one-experience-per-summon, completion-only advancement,
failure/abort retention, duplicate + concurrent event protection,
sequence independence, inter-summon and end-of-sequence cooldowns,
terminal experience, EOS expiry auto-reset, manual reset, restart
persistence, interrupted-run recovery, revision changes, missing
references, API contract + auth, and run-report trigger metadata.
"""

import json

import pytest

from runtime.speech import SpeechEngine, SimulatedSpeechProvider
from runtime.speech.rules import validate_rule
from runtime.speech.sequencer import (SEQUENCE_DEFAULTS,
                                      sequence_effective_members,
                                      sequence_to_group,
                                      validate_sequence,
                                      validate_sequences)
from tests.conftest import AUTH
from tests.test_speech import (FakeClock, FakeEvents, FakePcmSource,
                               rule, make_engine)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def seq(**over):
    s = {"id": "np", "name": "Operation North Pole",
         "members": ["exp-1", "exp-2", "exp-3"],
         "terminal_experience_id": "exp-4",
         "inter_summon_cooldown_s": 20,
         "end_of_sequence_cooldown_s": 1800}
    s.update(over)
    c, errs = validate_sequence(s)
    assert not errs, errs
    return c


def _seq_engine(seqs=None, rules=None, **kw):
    """Engine with a sequence-targeted summon rule wired to a launch
    recorder. sequences default to the 4-encounter ONP arc."""
    seqs = seqs if seqs is not None else [seq()]
    rules = rules or [rule(id="summon", phrase="bring santa",
                           experience_id=None,
                           sequence_id="np", cooldown_s=0)]
    launched = []

    def activation(exp_id, ctx=None):
        launched.append((exp_id, dict(ctx or {})))
        return {"outcome": "activated",
                "exec_id": f"e-{len(launched)}"}

    eng, prov, clock = make_engine(
        cfg={"activation_cooldown_s": 0,
             "inhibit_during_experience": False},
        rules=rules, activation=activation, sequences=seqs, **kw)
    return eng, prov, clock, launched


def _terminal(eng, exec_id, outcome="completed"):
    evt = {"completed": "experience_completed",
           "aborted": "experience_aborted",
           "faulted": "experience_faulted"}[outcome]
    eng.handle_exec_event(
        {"event_type": evt, "data": {"exec_id": exec_id}})


def _summon(prov, eng, clock, dt=0):
    if dt:
        clock.advance(dt)
    prov.feed_final("bring santa")
    eng._tick()


# ---------------------------------------------------------------------------
# sequence spec validation
# ---------------------------------------------------------------------------

class TestSequenceValidation:
    def test_spec_normalized(self):
        c, errs = validate_sequence(
            {"id": "s1", "name": "Arc", "description": "d",
             "members": ["a", "b"], "terminal_experience_id": "t",
             "inter_summon_cooldown_s": 15,
             "end_of_sequence_cooldown_s": 900})
        assert not errs
        assert c["selection"] == "ordered"
        assert c["enabled"] is True
        assert c["revision"] == 1

    def test_requires_id_and_members(self):
        _, errs = validate_sequence({"id": "", "members": []})
        assert any("sequence.id" in e for e in errs)
        assert any("members" in e for e in errs)

    def test_unknown_selection_rejected(self):
        _, errs = validate_sequence(
            {"id": "s", "members": ["a"], "selection": "random"})
        assert any("selection" in e for e in errs)

    def test_terminal_not_also_member(self):
        _, errs = validate_sequence(
            {"id": "s", "members": ["a"], "terminal_experience_id": "a"})
        assert any("terminal" in e for e in errs)

    def test_zero_cooldowns_allowed(self):
        c, errs = validate_sequence(
            {"id": "s", "members": ["a"],
             "inter_summon_cooldown_s": 0,
             "end_of_sequence_cooldown_s": 0})
        assert not errs
        assert c["inter_summon_cooldown_s"] == 0
        assert c["end_of_sequence_cooldown_s"] == 0

    def test_validate_sequences_dedup_and_collect_errors(self):
        clean, errs = validate_sequences(
            [{"id": "a", "members": ["x"]},
             {"id": "a", "members": ["y"]},
             {"id": "bad"}])
        assert list(clean) == ["a"]
        assert any("duplicate" in e for e in errs)
        assert any("members" in e for e in errs)

    def test_effective_members_appends_terminal(self):
        c = seq()
        assert sequence_effective_members(c) == \
            ["exp-1", "exp-2", "exp-3", "exp-4"]
        c2 = seq(terminal_experience_id=None)
        assert sequence_effective_members(c2) == \
            ["exp-1", "exp-2", "exp-3"]

    def test_sequence_to_group_mapping(self):
        g = sequence_to_group(seq())
        assert g["id"] == "np"
        assert g["members"] == ["exp-1", "exp-2", "exp-3", "exp-4"]
        assert g["mode"] == "ordered" and g["wrap"] is False
        assert g["cooldown_s"] == 20
        assert g["eos_cooldown_s"] == 1800


class TestRuleTargetValidation:
    def test_sequence_rule_needs_no_experience_id(self):
        c, errs = validate_rule({"id": "r", "phrase": "hi",
                                 "sequence_id": "np"})
        assert not errs
        assert c["target_type"] == "sequence"
        assert c["sequence_id"] == "np"

    def test_experience_rule_still_requires_target(self):
        _, errs = validate_rule({"id": "r", "phrase": "hi"})
        assert any("experience_id" in e for e in errs)

    def test_existing_rule_shape_unchanged(self):
        c = rule()
        assert c["target_type"] == "experience"
        assert c["sequence_id"] is None
        assert c["experience_id"] == "exp-1"


# ---------------------------------------------------------------------------
# progression
# ---------------------------------------------------------------------------

class TestProgression:
    def test_members_play_in_order_then_terminal(self):
        eng, prov, clock, launched = _seq_engine()
        for i, exp in enumerate(
                ["exp-1", "exp-2", "exp-3", "exp-4"]):
            _summon(prov, eng, clock, 25 if i else 0)
            assert launched[-1][0] == exp
            _terminal(eng, f"e-{i + 1}")
        st = eng.sequences()[0]["state"]
        assert st["completed"] is True
        assert st["position"] == 4 and st["length"] == 4
        assert st["status"] == "end_of_sequence_cooldown"

    def test_exactly_one_experience_per_summon(self):
        """A completed run never auto-launches the next member — every
        progression needs a fresh qualifying summon."""
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        assert len(launched) == 1        # completion launched nothing
        clock.advance(30)
        assert len(launched) == 1        # …and still nothing

    def test_aborted_run_does_not_advance(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1", "aborted")
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "exp-1"   # retried, not skipped

    def test_faulted_run_does_not_advance(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1", "faulted")
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "exp-1"

    def test_persistent_failure_proceeds_after_max_failures(self):
        """A member that keeps failing is honestly recorded 'failed'
        and the sequence proceeds — it can never wedge the arc."""
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(max_failures=2)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1", "faulted")
        _summon(prov, eng, clock, 1)
        _terminal(eng, "e-2", "faulted")
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "exp-2"
        hist = eng._sequencer.status()["np"]["history_detail"]
        assert hist[0]["outcome"] == "failed"

    def test_failed_start_does_not_advance(self):
        """Director rejection (busy/not_found) leaves the member next."""
        eng, prov, clock, launched = _seq_engine()
        eng._request_activation = \
            lambda e, c=None: {"outcome": "rejected",
                               "reason": "busy"}
        _summon(prov, eng, clock)
        assert eng.status()["last_match"]["reason"] == "busy"
        eng._request_activation = \
            lambda e, c=None: launched.append((e, c)) or \
            {"outcome": "activated", "exec_id": "x1"}
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "exp-1"

    def test_no_overlapping_summons(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _summon(prov, eng, clock, 1)     # exec still in flight
        assert len(launched) == 1
        assert eng.status()["last_match"]["reason"] == \
            "sequence_in_flight"

    def test_duplicate_terminal_event_ignored(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        _terminal(eng, "e-1")            # duplicate — no double-advance
        st = eng._sequencer.status()["np"]["history"]
        assert st == ["exp-1"]
        _summon(prov, eng, clock, 25)
        assert launched[-1][0] == "exp-2"

    def test_late_event_for_unknown_exec_ignored(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "ghost-exec")     # no pending match — ignored
        _terminal(eng, "e-1")
        st = eng._sequencer.status()["np"]["history"]
        assert st == ["exp-1"]

    def test_sequences_progress_independently(self):
        seqs = [seq(), seq(id="other", members=["o1", "o2"],
                           terminal_experience_id=None)]
        rules = [rule(id="summon", phrase="bring santa",
                      experience_id=None, sequence_id="np",
                      cooldown_s=0),
                 rule(id="summon2", phrase="call elves",
                      experience_id=None, sequence_id="other",
                      cooldown_s=0)]
        eng, prov, clock, launched = _seq_engine(seqs=seqs, rules=rules)
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        clock.advance(25)
        prov.feed_final("call elves")
        eng._tick()
        assert launched[-1][0] == "o1"
        clock.advance(25)
        _summon(prov, eng, clock)
        assert launched[-1][0] == "exp-2"   # np position unaffected

    def test_missing_sequence_rejects(self):
        eng, prov, clock, launched = _seq_engine(
            rules=[rule(id="summon", phrase="bring santa",
                        experience_id=None, sequence_id="gone",
                        cooldown_s=0)])
        _summon(prov, eng, clock)
        assert not launched
        assert eng.status()["last_match"]["reason"] == \
            "sequence_missing"

    def test_disabled_sequence_rejects(self):
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(enabled=False)])
        _summon(prov, eng, clock)
        assert not launched
        assert eng.status()["last_match"]["reason"] == \
            "sequence_disabled"


# ---------------------------------------------------------------------------
# cooldowns
# ---------------------------------------------------------------------------

class TestCooldowns:
    def test_inter_summon_cooldown(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        _summon(prov, eng, clock, 5)     # inside 20 s inter-summon
        assert len(launched) == 1
        assert eng.status()["last_match"]["reason"] == \
            "sequence_cooldown"
        _summon(prov, eng, clock, 16)    # past it
        assert launched[-1][0] == "exp-2"

    def test_repeated_attempts_do_not_extend_cooldown(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        _summon(prov, eng, clock, 5)
        _summon(prov, eng, clock, 5)
        _summon(prov, eng, clock, 11)    # 21 s after completion
        assert launched[-1][0] == "exp-2"

    def test_end_of_sequence_cooldown_then_auto_reset(self):
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(members=["a", "b"],
                      terminal_experience_id=None,
                      inter_summon_cooldown_s=5,
                      end_of_sequence_cooldown_s=60)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        clock.advance(6)
        _summon(prov, eng, clock)
        _terminal(eng, "e-2")            # final member completed
        _summon(prov, eng, clock, 10)    # inside EOS window
        assert len(launched) == 2
        assert eng.status()["last_match"]["reason"] == \
            "sequence_end_of_sequence_cooldown"
        _summon(prov, eng, clock, 51)    # EOS expired — back to start
        assert launched[-1][0] == "a"

    def test_final_member_uses_eos_not_inter_summon(self):
        """The two cooldowns never stack — the terminal completion
        opens the EOS window instead of the inter-summon one."""
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(members=["a", "b"], terminal_experience_id=None,
                      inter_summon_cooldown_s=5,
                      end_of_sequence_cooldown_s=60)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        clock.advance(6)
        _summon(prov, eng, clock)
        _terminal(eng, "e-2")
        _summon(prov, eng, clock, 6)     # past inter — still EOS-blocked
        assert eng.status()["last_match"]["reason"] == \
            "sequence_end_of_sequence_cooldown"

    def test_zero_inter_summon_cooldown(self):
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(members=["a", "b"], terminal_experience_id=None,
                      inter_summon_cooldown_s=0,
                      end_of_sequence_cooldown_s=0)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "b"
        _terminal(eng, "e-2")
        _summon(prov, eng, clock, 1)     # zero EOS — immediate restart
        assert launched[-1][0] == "a"

    def test_rule_cooldown_still_honored(self):
        """Rule cooldown and sequence cooldown are independent windows
        — both checked, never summed."""
        rules = [rule(id="summon", phrase="bring santa",
                      experience_id=None, sequence_id="np",
                      cooldown_s=100)]
        eng, prov, clock, launched = _seq_engine(rules=rules)
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        _summon(prov, eng, clock, 25)    # past inter-summon, inside rule
        assert len(launched) == 1
        assert eng.status()["last_match"]["reason"] == "cooldown"


# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------

class TestReset:
    def test_manual_reset_returns_to_start(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        res = eng.reset_group_history("np")
        assert res["reset"] is True
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "exp-1"

    def test_reset_clears_cooldowns(self):
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(members=["a", "b"], terminal_experience_id=None,
                      inter_summon_cooldown_s=60,
                      end_of_sequence_cooldown_s=60)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        clock.advance(6)
        _summon(prov, eng, clock)
        _terminal(eng, "e-2")            # EOS open
        eng.reset_group_history("np")
        _summon(prov, eng, clock, 1)
        assert launched[-1][0] == "a"

    def test_reset_refused_during_active_run(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)        # exec in flight
        res = eng.reset_group_history("np")
        assert res["reset"] is False
        assert res["reason"] == "run_active"

    def test_reset_all_refused_while_any_run_active(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        res = eng.reset_group_history()
        assert res["reset"] is False
        assert res["reason"] == "run_active"


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------

class TestPersistence:
    def test_progression_survives_restore(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        snap = eng._sequencer.snapshot()
        eng2, prov2, clock2, launched2 = _seq_engine(
            groups_state=snap)
        clock2.advance(25)
        _summon(prov2, eng2, clock2)
        assert launched2[-1][0] == "exp-2"

    def test_eos_window_survives_restore(self):
        eng, prov, clock, launched = _seq_engine(
            seqs=[seq(members=["a"], terminal_experience_id=None,
                      inter_summon_cooldown_s=0,
                      end_of_sequence_cooldown_s=60)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        snap = eng._sequencer.snapshot()
        eng2, prov2, clock2, launched2 = _seq_engine(
            seqs=[seq(members=["a"], terminal_experience_id=None,
                      inter_summon_cooldown_s=0,
                      end_of_sequence_cooldown_s=60)],
            groups_state=snap)
        clock2.advance(30)               # still inside EOS window
        _summon(prov2, eng2, clock2)
        assert not launched2
        assert eng2.status()["last_match"]["reason"] == \
            "sequence_end_of_sequence_cooldown"

    def test_interrupted_run_never_counts_completed(self):
        """Pending is intentionally not persisted — a runtime restart
        mid-experience leaves the member next, never consumed."""
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)        # exec in flight — "power cut"
        snap = eng._sequencer.snapshot()
        assert not any("pending" in v and v["pending"]
                       for v in snap.values())
        eng2, prov2, clock2, launched2 = _seq_engine(
            groups_state=snap)
        clock2.advance(25)
        _summon(prov2, eng2, clock2)
        assert launched2[-1][0] == "exp-1"   # retried, never replayed

    def test_persist_payload_includes_sequences(self):
        saved = []
        eng, prov, clock, launched = _seq_engine(
            persist_cb=saved.append)
        eng.upsert_sequence(seq(id="s2", members=["x"]))
        assert saved and \
            saved[-1]["sequences"][-1]["id"] == "s2"

    def test_corrupted_snapshot_restores_clean(self):
        eng, prov, clock, launched = _seq_engine(
            groups_state={"np": {"history": "not-a-list",
                                 "cooldown_until": "junk"}})
        clock.advance(1)
        _summon(prov, eng, clock)
        assert launched[-1][0] == "exp-1"


# ---------------------------------------------------------------------------
# sequence CRUD on the engine
# ---------------------------------------------------------------------------

class TestSequenceCrud:
    def test_upsert_creates_and_bumps_revision(self):
        eng, prov, clock, launched = _seq_engine(seqs=[])
        res = eng.upsert_sequence(
            {"id": "s1", "members": ["a", "b"]})
        assert res["revision"] == 1
        res = eng.upsert_sequence(
            {"id": "s1", "members": ["a", "b", "c"]})
        assert res["revision"] == 2      # spec changed
        res = eng.upsert_sequence(
            {"id": "s1", "members": ["a", "b", "c"]})
        assert res["revision"] == 2      # identical — no bump

    def test_upsert_rejects_invalid(self):
        eng, _, _, _ = _seq_engine(seqs=[])
        res = eng.upsert_sequence({"id": "s1"})
        assert res["errors"]

    def test_delete_unreferenced(self):
        eng, _, _, _ = _seq_engine(seqs=[seq(id="free",
                                           members=["x"])])
        assert eng.delete_sequence("free")["deleted"] is True

    def test_delete_referenced_refused(self):
        eng, _, _, _ = _seq_engine()
        res = eng.delete_sequence("np")
        assert res["deleted"] is False
        assert res["reason"] == "referenced"
        assert res["rules"] == ["summon"]

    def test_set_sequences_replaces_all(self):
        eng, _, _, _ = _seq_engine(
            rules=[rule(id="r", phrase="hi", experience_id="e")])
        res = eng.set_sequences([{"id": "only", "members": ["z"]}])
        assert res["count"] == 1
        assert [s["id"] for s in eng.sequences()] == ["only"]

    def test_set_sequences_refuses_dropping_referenced(self):
        """Bulk replace gets the same protection as delete — a rule-
        referenced sequence can't be silently orphaned."""
        eng, _, _, _ = _seq_engine()
        res = eng.set_sequences([{"id": "other", "members": ["z"]}])
        assert res.get("errors")
        assert "np" in res["errors"][0]
        assert [s["id"] for s in eng.sequences()] == ["np"]

    def test_reordered_members_deterministic(self):
        """History tracks completed experience ids — reordering the
        spec can never silently replay a completed member."""
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")            # exp-1 done
        eng.upsert_sequence(
            seq(members=["exp-3", "exp-1", "exp-2"]))  # reordered
        _summon(prov, eng, clock, 25)
        assert launched[-1][0] == "exp-3"   # first unplayed member


# ---------------------------------------------------------------------------
# runtime API contract
# ---------------------------------------------------------------------------

class TestSequenceAPI:
    def test_crud_endpoints(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/sequences",
                                json={"sequence": seq()}, headers=AUTH)
        assert r.status_code == 200
        r = runtime_client.get("/api/v1/speech/sequences", headers=AUTH)
        seqs = r.get_json()["data"]["sequences"]
        assert seqs[0]["id"] == "np"
        assert seqs[0]["state"]["status"] in (
            "ready", "disabled")
        assert seqs[0]["state"]["length"] == 4
        r = runtime_client.delete("/api/v1/speech/sequences/np",
                                  headers=AUTH)
        assert r.status_code == 200

    def test_delete_referenced_conflict(self, runtime_client):
        runtime_client.post("/api/v1/speech/sequences",
                            json={"sequence": seq()}, headers=AUTH)
        runtime_client.post("/api/v1/speech/rules",
                            json={"rule": {
                                "id": "r1", "phrase": "bring santa",
                                "sequence_id": "np"}}, headers=AUTH)
        r = runtime_client.delete("/api/v1/speech/sequences/np",
                                  headers=AUTH)
        assert r.status_code == 409
        assert "r1" in r.get_json()["error"]["message"]

    def test_validation_errors_surface(self, runtime_client):
        r = runtime_client.post("/api/v1/speech/sequences",
                                json={"sequence": {"id": "x"}},
                                headers=AUTH)
        assert r.status_code == 400

    def test_unauthorized(self, runtime_client):
        assert runtime_client.get(
            "/api/v1/speech/sequences").status_code == 401
        assert runtime_client.post(
            "/api/v1/speech/sequences", json={}).status_code == 401
        assert runtime_client.post(
            "/api/v1/speech/sequences/reset",
            json={}).status_code == 401

    def test_reset_endpoint(self, runtime_client):
        runtime_client.post("/api/v1/speech/sequences",
                            json={"sequence": seq()}, headers=AUTH)
        r = runtime_client.post("/api/v1/speech/sequences/reset",
                                json={"sequence_id": "np"},
                                headers=AUTH)
        assert r.status_code == 200
        assert r.get_json()["data"]["reset"] is True

    def test_sequences_persist_to_speech_file(self, runtime_ctx):
        eng = runtime_ctx.speech
        eng.upsert_sequence(seq())
        saved = json.loads(
            runtime_ctx._speech_file.read_text())
        assert saved["sequences"][0]["id"] == "np"


# ---------------------------------------------------------------------------
# run reporting + observability
# ---------------------------------------------------------------------------

class TestReporting:
    def test_activation_ctx_carries_sequence_meta(self):
        eng, prov, clock, launched = _seq_engine()
        _summon(prov, eng, clock)
        ctx = launched[-1][1]
        s = ctx["sequence"]
        assert s["id"] == "np" and s["revision"] == 1
        assert s["length"] == 4 and s["position"] == 0
        assert s["terminal"] is False

    def test_terminal_invocation_flagged(self):
        eng, prov, clock, launched = _seq_engine()
        for i in range(3):
            _summon(prov, eng, clock, 25 if i else 0)
            _terminal(eng, f"e-{i + 1}")
        _summon(prov, eng, clock, 25)
        assert launched[-1][1]["sequence"]["terminal"] is True
        assert launched[-1][0] == "exp-4"

    def test_report_trigger_preserves_sequence(self):
        """The reporting layer must carry trigger.sequence into the
        execution record — the run-report integration contract."""
        from runtime.reporting import ExecutionRecorder
        rec = ExecutionRecorder(store=None, config={})
        rec.on_event({
            "event_type": "experience_started",
            "timestamp": 1234.0,
            "data": {"exec_id": "exec-9", "exp_id": "exp-4",
                     "exp_name": "Rudolph", "version": 1,
                     "trigger": {"kind": "voice_activation",
                                 "source": "summon",
                                 "sequence": {
                                     "id": "np", "name": "ONP",
                                     "revision": 2, "position": 3,
                                     "length": 4, "terminal": True}}}})
        ex = rec._open["exec:exec-9"].rep["execution"]
        assert ex["trigger"]["kind"] == "voice_activation"
        assert ex["trigger"]["sequence"]["id"] == "np"
        assert ex["trigger"]["sequence"]["terminal"] is True
        rec._stop.set()

    def test_rejected_summon_recorded_without_run(self):
        """Rejected sequence activations emit bounded journal records —
        no experience run is created."""
        evs = FakeEvents()
        eng, prov, clock, launched = _seq_engine(
            events=evs, seqs=[seq(enabled=False)])
        _summon(prov, eng, clock)
        assert not launched
        rej = [e for e in evs.events
               if e["type"] == "speech.activation.rejected"]
        assert rej and rej[-1]["data"]["reason"] == "sequence_disabled"

    def test_selection_evidence_in_events(self):
        evs = FakeEvents()
        eng, prov, clock, launched = _seq_engine(events=evs)
        _summon(prov, eng, clock)
        m = [e for e in evs.events
             if e["type"] == "speech.activation.matched"]
        assert m and m[-1]["data"]["sequence"]["id"] == "np"
        g = m[-1]["data"]["group"]
        assert g["reason"] == "next_in_sequence"
        assert g["candidates"]

    def test_sequence_updated_event_marks_eos(self):
        evs = FakeEvents()
        eng, prov, clock, launched = _seq_engine(
            events=evs,
            seqs=[seq(members=["a"], terminal_experience_id=None,
                      inter_summon_cooldown_s=0,
                      end_of_sequence_cooldown_s=60)])
        _summon(prov, eng, clock)
        _terminal(eng, "e-1")
        upd = [e for e in evs.events
               if e["type"] == "speech.sequence_updated"]
        assert upd[-1]["data"]["end_of_sequence"] is True


# ---------------------------------------------------------------------------
# legacy compat — inline group rules unaffected
# ---------------------------------------------------------------------------

class TestLegacyGroupCompat:
    def test_inline_group_rules_still_work(self):
        """Pre-sequence rules embedding a group spec keep their exact
        semantics — no migration needed."""
        GROUP = {"id": "enc", "members": ["g1", "g2"], "mode": "ordered",
                 "cooldown_s": 5}
        rules = [rule(id="legacy", phrase="old summon",
                      experience_id="g1", group=GROUP, cooldown_s=0)]
        launched = []
        eng, prov, clock = make_engine(
            cfg={"activation_cooldown_s": 0,
                 "inhibit_during_experience": False},
            rules=rules,
            activation=lambda e, c=None: launched.append(e) or
            {"outcome": "activated",
             "exec_id": f"l-{len(launched)}"})
        prov.feed_final("old summon")
        assert launched[-1] == "g1"
        _terminal(eng, "l-1")
        clock.advance(6)
        prov.feed_final("old summon")
        assert launched[-1] == "g2"
        _terminal(eng, "l-2")
        clock.advance(6)
        prov.feed_final("old summon")    # exhausted — no wrap, no eos
        assert len(launched) == 2
        assert eng.status()["last_match"]["reason"] == \
            "group_sequence_complete"

    def test_standalone_rule_unaffected(self):
        """An independent experience rule must not advance or affect
        the Santa sequence (Rite of Calibration stays separate)."""
        rules = [rule(id="summon", phrase="bring santa",
                      experience_id=None, sequence_id="np",
                      cooldown_s=0),
                 rule(id="calibrate", phrase="wake mirror",
                      experience_id="rite", cooldown_s=0)]
        eng, prov, clock, launched = _seq_engine(rules=rules)
        prov.feed_final("wake mirror")
        eng._tick()
        assert launched[-1][0] == "rite"
        assert launched[-1][1]["sequence"] is None
        st = eng.sequences()[0]["state"]
        assert st["position"] == 0       # sequence untouched
