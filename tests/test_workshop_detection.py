"""Workshop speech-detection investigation — R0430.

Reproduces the functional failure: the operator's first answer
fragmented into three above-threshold bursts separated by sub-threshold
frames, each under min_speech_ms (300 ms) — every fragment was
discarded, no response_complete was emitted, and the operator had to
repeat the answer. The reported metrics (6 speech-starts, 450 ms speech,
complete at 11.04 s > 10 s timeout) match the engine mechanics exactly.

These tests document CURRENT behavior — they are the reproduction
evidence for the investigation, not the fix.
"""

from runtime.interaction import InteractionEngine, SimulatedMicProvider


def _mk(cfg=None, playback=None):
    evs = []
    t = [1000.0]
    eng = InteractionEngine(
        provider=SimulatedMicProvider(cfg or {}),
        on_director_event=lambda e: evs.append(e["type"]),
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


# ---------------------------------------------------------------------------
# R0430 first answer — cumulative 500 ms of speech, fragmented, all rejected
# ---------------------------------------------------------------------------

def test_fragmented_answer_never_completes():
    """Three bursts (200 + 150 + 100 ms = 450 ms cumulative) each under
    the 300 ms contiguous minimum → three speech_started events, three
    discards, session still listening — exactly the R0430 first answer."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    assert eng.state == "listening"

    for frames in (4, 3, 2):            # 200ms, 150ms, 100ms bursts
        _spk(eng, frames)
        _sil(eng, 1)                    # ONE 50 ms dip ends the burst
        assert eng.state == "listening"     # discarded, back to listening

    assert evs.count("interaction.speech_started") == 3
    assert "interaction.response_complete" not in evs
    assert eng._discarded_starts == 3
    # cumulative speech was 450 ms — WELL over the 300 ms minimum —
    # but contiguity is required, so none of it qualified
    assert eng._total_speech_ms == 450.0


def test_single_frame_dip_resets_accumulation():
    """One sub-threshold frame mid-utterance discards 250 ms of
    accumulated speech — a plosive gap or breath resets the clock."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 5)                        # 250 ms accumulated
    _sil(eng, 1)                        # single 50 ms dip
    assert eng.state == "listening"
    assert eng._speech_ms == 0.0        # accumulator zeroed
    _spk(eng, 5)                        # another 250 ms — restarts at 0
    _sil(eng, 1)
    assert eng.state == "listening"     # 500 ms total speech, still none
    assert eng._discarded_starts == 2


# ---------------------------------------------------------------------------
# post-qualification asymmetry — after 300 ms the SAME dips are tolerated
# ---------------------------------------------------------------------------

def test_dips_tolerated_only_after_qualification():
    """Once 300 ms contiguous speech has qualified, subsequent dips
    enter EOS and resumed speech re-accumulates — the fragility is only
    in the first 300 ms of each utterance attempt."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 8)                        # 400 ms — qualified
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    _spk(eng, 3)                        # resume — same utterance
    assert eng.state == "speech_active"
    assert eng._speech_ms == 550.0      # keeps accumulating
    _sil(eng, 1)
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"


# ---------------------------------------------------------------------------
# R0430 end-to-end — repeat answer completes past the 10 s deadline
# ---------------------------------------------------------------------------

def test_in_flight_utterance_outlives_response_timeout():
    """Non-classifying sessions only enforce response_timeout_s while
    LISTENING — an utterance in flight at the deadline completes via
    the EOS path, explaining R0430's 11.04 s > 10 s completion."""
    eng, evs, t = _mk(cfg={"response_timeout_s": 10})
    eng.arm(); eng.tick()
    listen_at = t[0]

    _spk(eng, 4); _sil(eng, 1)          # first answer: 3 fragments
    _spk(eng, 3); _sil(eng, 1)
    _spk(eng, 2); _sil(eng, 1)
    assert evs.count("interaction.speech_started") == 3

    t[0] = listen_at + 9.4              # operator repeats at ~8–9.4 s
    _spk(eng, 9)                        # second answer: 450 ms contiguous
    _sil(eng, 1)
    assert eng.state == "end_of_speech_candidate"
    t[0] += 1.6                         # end_silence 1.5 s → ~11.05 s
    eng.tick()
    assert eng.state == "response_complete"
    # completed at ~11.05 s — past the configured 10 s timeout, because
    # the deadline is skipped while a non-classifying utterance is in
    # flight (window_states == (LISTENING,))


def test_timeout_only_fires_while_pure_listening():
    """The 10 s deadline DOES fire if the session is quiescent at the
    mark — the bypass is specifically utterances in flight."""
    eng, evs, t = _mk(cfg={"response_timeout_s": 10})
    eng.arm(); eng.tick()
    _spk(eng, 4); _sil(eng, 1)          # fragmented, discarded
    t[0] += 11.0                        # no second answer this time
    eng.tick()
    assert eng.state == "timeout"


# ---------------------------------------------------------------------------
# diagnostic concealment — completion data reports only the LAST utterance
# ---------------------------------------------------------------------------

def test_response_complete_reports_final_utterance_only():
    """The completion event's speech_ms/peak_dbfs describe the accepted
    utterance; the discarded first answer leaves only a speech_started
    count — the session counters exist (_speech_evidence) but are only
    attached to timeout/unrecognized outcomes, not response_complete."""
    eng, evs, t = _mk()
    eng.arm(); eng.tick()
    _spk(eng, 4); _sil(eng, 1)          # discarded first answer
    _spk(eng, 8)                        # accepted: 400 ms at -30 dBFS
    _sil(eng, 1)
    t[0] += 2.0
    eng.tick()
    assert eng.state == "response_complete"
    # _speech_ms/peak describe only the second utterance; the three
    # discarded starts exist in counters but not in the event payload
    assert eng._utterance_starts == 2
    assert eng._discarded_starts == 1
    assert eng._total_speech_ms == 600.0    # session-wide truth
