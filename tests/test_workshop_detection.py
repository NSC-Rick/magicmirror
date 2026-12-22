"""Workshop speech-detection fix — R0430.

Root cause: `min_speech_ms` (300 ms) required CONTIGUOUS above-threshold
frames — one 50 ms sub-threshold frame while below the minimum
discarded the entire accumulated utterance, fragmenting natural speech
(syllable gaps, plosive closures, breath) into rejected bursts.

Fix: an unqualified burst now holds a bounded bridge window
(`bridge_ms`, 300 ms) instead of instant-discarding. Speech resumed
inside the window continues accumulating — silent frames never count
toward the minimum — and silence outlasting the window discards the
burst exactly as before. Qualified utterances keep the full
`end_silence_ms` endpoint window; response-timeout, playback-
suppression and session-reset semantics are unchanged.
"""

from runtime.interaction import InteractionEngine, SimulatedMicProvider


def _mk(cfg=None, playback=None):
    evs = []
    t = [1000.0]
    eng = InteractionEngine(
        provider=SimulatedMicProvider(cfg or {}),
        on_director_event=lambda e: evs.append(e),
        playback_active=playback or (lambda: False),
        now=lambda: t[0], auto_tick=False,
        cfg=cfg or {})
    eng.provider._stop.set()
    return eng, evs, t


def _spk(eng, n):
    for _ in range(n):
        eng.provider.feed(-30.0)


def _sil(eng, n):
    for _ in range(n):
        eng.provider.feed(-80.0)


def _types(evs):
    return [e["type"] for e in evs]


# ---------------------------------------------------------------------------
# R0430 — the first answer now completes; no repeat needed
# ---------------------------------------------------------------------------

def test_fragmented_first_answer_completes():
    """Three bursts (200 + 150 + 100 ms) separated by 50 ms dips now
    bridge into ONE utterance — 450 ms cumulative qualifies, the
    response completes, the operator never has to repeat."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()

    for frames in (4, 3, 2):            # R0430 first-answer pattern
        _spk(eng, frames)
        _sil(eng, 1)                    # 50 ms dip — bridged, not fatal
        assert eng._speech_ms > 0       # accumulator preserved
    _sil(eng, 1)                        # answer ends
    assert eng.state == "end_of_speech_candidate"
    t[0] += 2.0                         # end_silence
    eng.tick()
    assert eng.state == "response_complete"
    assert eng._discarded_starts == 0


def test_cumulative_speech_across_bridged_gaps():
    """Qualifying speech accumulates ACROSS bridged gaps; the silent
    frames inside gaps do not count toward the 300 ms minimum."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 2)                        # 100 ms
    _sil(eng, 3)                        # 150 ms gap — inside bridge
    assert eng.state == "end_of_speech_candidate"
    _spk(eng, 4)                        # +200 ms = 300 ms total
    assert eng.state == "speech_active"
    assert eng._speech_ms == 300.0      # only speaking frames counted
    _sil(eng, 1)
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"


# ---------------------------------------------------------------------------
# rejection preserved — noise bursts and over-wide gaps still fail
# ---------------------------------------------------------------------------

def test_isolated_noise_burst_rejected():
    """A single <300 ms blip with silence past the bridge window is
    discarded — HVAC clicks and knocks still can't answer for a guest."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 3)                        # 150 ms knock
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"   # bridging
    t[0] += 0.4                         # 400 ms > bridge_ms 300
    eng.tick()
    assert eng.state == "listening"
    assert eng._discarded_starts == 1
    assert eng._speech_ms == 0.0
    assert eng._qualified_utterances == 0
    assert "interaction.response_complete" not in _types(evs)


def test_gap_beyond_bridge_splits_utterances():
    """Bursts separated by MORE than bridge_ms are separate attempts —
    the first is discarded, the second starts the accumulator fresh."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 3)                        # 150 ms
    _sil(eng, 1)
    t[0] += 0.4                         # gap 400+50 ms > 300 bridge
    eng.tick()
    assert eng.state == "listening"
    assert eng._discarded_starts == 1
    _spk(eng, 3)                        # new attempt — 150 ms again
    _sil(eng, 1)
    t[0] += 0.4
    eng.tick()
    assert eng.state == "listening"     # still no qualifying utterance
    assert eng._discarded_starts == 2
    t[0] += 12.0                        # session eventually times out
    eng.tick()
    assert eng.state == "timeout"


# ---------------------------------------------------------------------------
# unaffected paths — continuous speech, EOS, timeout, classification
# ---------------------------------------------------------------------------

def test_continuous_speech_unaffected():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 8)                        # 400 ms contiguous — as before
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"
    assert eng._qualified_utterances == 1


def test_classifying_session_unaffected():
    """`responses` sessions: a bridged utterance still ends via
    speech_ended + recycle to listening, and the response window keeps
    applying in every active state."""
    spec = {"categories": {"yes": ["yes", "yeah"],
                           "no": ["no", "nope"],
                           "unsure": ["not sure", "maybe"]},
            "timeout_s": 30}
    eng, evs, t = _mk()
    eng.arm({"responses": spec}); eng.tick()
    _spk(eng, 2); _sil(eng, 3); _spk(eng, 4)   # bridged 300 ms
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    t[0] += 2.0                          # end_silence, not bridge —
    eng.tick()                           # qualified utterance
    assert eng.state == "listening"      # recycled for classification
    assert eng._discarded_starts == 0


def test_classifying_unqualified_bridge_discard():
    """A sub-minimum blip in a classifying session also discards at
    bridge expiry — same rejection, session keeps listening."""
    spec = {"categories": {"yes": ["yes"]}, "timeout_s": 30}
    eng, evs, t = _mk()
    eng.arm({"responses": spec}); eng.tick()
    _spk(eng, 2); _sil(eng, 1)
    t[0] += 0.4
    eng.tick()
    assert eng.state == "listening"
    assert eng._discarded_starts == 1


def test_timeout_still_fires_while_pure_listening():
    eng, evs, t = _mk(cfg={"response_timeout_s": 10})
    eng.arm(); eng.tick()
    _spk(eng, 2); _sil(eng, 1)
    t[0] += 0.4                          # bridge expires → discard
    eng.tick()
    t[0] += 11.0
    eng.tick()
    assert eng.state == "timeout"


def test_in_flight_utterance_still_outlives_timeout():
    """Preserved semantics: a non-classifying utterance in flight at
    the deadline completes via EOS — the 11.04 s > 10 s completion."""
    eng, evs, t = _mk(cfg={"response_timeout_s": 10})
    eng.arm(); eng.tick()
    t[0] += 9.4
    _spk(eng, 9)                        # 450 ms
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    t[0] += 1.6                         # ~11.05 s
    eng.tick()
    assert eng.state == "response_complete"


def test_cancel_during_bridge():
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 2); _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    eng.cancel("test")
    assert eng.state == "cancelled"


def test_playback_suppression_gate_unchanged():
    """arm() while dialogue is sounding waits for quiescence +
    suppress_ms before LISTENING — bridge changes nothing."""
    live = {"on": True}
    eng, evs, t = _mk(playback=lambda: live["on"],
                      cfg={"suppress_ms": 500})
    eng.arm(); eng.tick()
    assert eng.state == "armed"
    live["on"] = False
    t[0] += 0.6                          # past suppress window
    eng.tick()
    assert eng.state == "listening"


def test_bridge_state_no_carryover_between_sessions():
    """A bridged-but-unqualified burst cannot leak into the next
    session — arm() resets the accumulator and EOS anchor."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 3); _sil(eng, 1)          # 150 ms bridged, never expires
    eng.arm(); eng.tick()               # new session
    assert eng._speech_ms == 0.0
    assert eng._eos_at is None
    assert eng._utterance_starts == 0
    assert eng._discarded_starts == 0
    _spk(eng, 6); _sil(eng, 1)          # fresh 300 ms contiguous
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"


# ---------------------------------------------------------------------------
# session evidence on the success path
# ---------------------------------------------------------------------------

def test_response_complete_carries_session_evidence():
    """Rejected segments no longer concealed — response_complete now
    includes speech_starts/discarded/qualified/total_speech_ms so the
    run report shows the fragmented first attempt."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 2); _sil(eng, 1)
    t[0] += 0.4; eng.tick()             # first attempt discarded
    _spk(eng, 8); _sil(eng, 1)          # accepted answer
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"
    ev = eng._last_event["data"]["session_evidence"]
    assert ev["speech_starts"] == 2
    assert ev["discarded_starts"] == 1
    assert ev["qualified_utterances"] == 1
    assert ev["total_speech_ms"] == 500
    assert ev["peak_dbfs"] == -30.0
