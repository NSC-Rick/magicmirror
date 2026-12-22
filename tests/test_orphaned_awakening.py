"""Orphaned AWAKENING state — R0377–R0380.

play_media / play_category lift DORMANT→AWAKENING ("playback start") so
a clip presents on an awake mirror. For standalone (non-director)
playback nothing handed the state back: natural EOF emitted
playback_completed but left AWAKENING orphaned — director IDLE, no
owner, no AWAKENING timeout — and the dormant-gated summoning rule
rejected every voice activation until a manual Black/Dormant command.

These tests pin the lifecycle cleanup: a current-generation terminal
playback event (ended / stopped / error) restores DORMANT when no
lifecycle owner is active, and must NOT steal the state while an
experience, a newer play or a GIE session owns it.
"""

from types import SimpleNamespace

import pytest

from shared import constants as C
from runtime.main import RuntimeContext
from runtime.state_machine import StateMachine


# ---------------------------------------------------------------------------
# ctx stub — the unbound-method style used by test_resilience
# ---------------------------------------------------------------------------

def _ctx(state=C.STATE_DORMANT, *, gen=1, exec_=None,
         interaction_state="idle"):
    logged = []

    def _log(etype, message, **kw):
        logged.append(etype)

    sm = StateMachine()
    sm._state = state                       # direct seed, like force()
    sm.state_since = 0.0
    ctx = SimpleNamespace(
        sm=sm,
        config=SimpleNamespace(device_id="test-device"),
        events=SimpleNamespace(log=_log),
        director=SimpleNamespace(
            _exec=exec_,
            enqueue_event=lambda e: None,
        ),
        interaction=SimpleNamespace(
            state=interaction_state,
            notify_playback_event=lambda n: None,
        ),
        speech=None,
        media=SimpleNamespace(
            tracker=SimpleNamespace(generation=gen)),
        _logged=logged)
    ctx._restore_unowned_wake = \
        lambda s: RuntimeContext._restore_unowned_wake(ctx, s)
    return ctx


def _snapshot(gen=1, asset="preview.mp4"):
    return {"generation": gen, "asset_name": asset,
            "status": C.PB_COMPLETED, "backend": "test",
            "asset_id": "a-1", "player_session": "s-1",
            "exec_id": None, "item_index": 0, "loop": False,
            "vout_mapped": True, "last_error": None,
            "position_ms": None, "duration_ms": 39600}


def _terminal(ctx, name, gen=1):
    RuntimeContext._on_player_event(ctx, name, _snapshot(gen))


# ---------------------------------------------------------------------------
# T01 — DORMANT → manual playback → natural EOF restores DORMANT
# ---------------------------------------------------------------------------

class TestNaturalEndRestoresDormant:
    def test_eof_returns_to_dormant(self):
        """R0377 reproduction: manual play wakes, EOF must hand back."""
        ctx = _ctx(C.STATE_DORMANT)
        ctx.sm.transition(C.STATE_AWAKENING, "playback start")
        _terminal(ctx, "ended")
        assert ctx.sm.state == C.STATE_DORMANT

    def test_state_transition_logged_via_callback(self):
        transitions = []
        ctx = _ctx(C.STATE_DORMANT)
        ctx.sm._on_transition = lambda p, n, r: transitions.append(
            (p, n, r))
        ctx.sm.transition(C.STATE_AWAKENING, "playback start")
        _terminal(ctx, "ended")
        assert transitions[-1][:2] == (C.STATE_AWAKENING, C.STATE_DORMANT)


# ---------------------------------------------------------------------------
# T02 — consecutive plays: stale events can't steal the wake
# ---------------------------------------------------------------------------

class TestConsecutivePlays:
    def test_stale_generation_event_does_not_restore(self):
        """play N+1 owns AWAKENING; play N's trailing 'ended' must not
        drop the mirror to DORMANT mid-play."""
        ctx = _ctx(C.STATE_DORMANT, gen=2)
        ctx.sm.transition(C.STATE_AWAKENING, "playback start")
        _terminal(ctx, "ended", gen=1)      # superseded generation
        assert ctx.sm.state == C.STATE_AWAKENING
        _terminal(ctx, "ended", gen=2)      # current generation
        assert ctx.sm.state == C.STATE_DORMANT

    def test_two_full_cycles(self):
        ctx = _ctx(C.STATE_DORMANT, gen=1)
        for gen in (1, 2):
            ctx.media.tracker.generation = gen
            ctx.sm.transition(C.STATE_AWAKENING, "playback start")
            _terminal(ctx, "ended", gen=gen)
            assert ctx.sm.state == C.STATE_DORMANT


# ---------------------------------------------------------------------------
# T03/T04 — a directed experience owns the wake; media events don't
# ---------------------------------------------------------------------------

class TestExperienceOwnedWake:
    def test_director_exec_blocks_restore(self):
        ctx = _ctx(C.STATE_AWAKENING, exec_={"id": "x-1"})
        _terminal(ctx, "ended")
        assert ctx.sm.state == C.STATE_AWAKENING

    def test_gie_session_blocks_restore(self):
        """A guest-interaction session may outlive the clip that armed
        it — don't force DORMANT mid-session."""
        ctx = _ctx(C.STATE_AWAKENING, interaction_state="listening")
        _terminal(ctx, "ended")
        assert ctx.sm.state == C.STATE_AWAKENING


# ---------------------------------------------------------------------------
# T05/T08 — explicit stop and playback failure also clean up
# ---------------------------------------------------------------------------

class TestTerminalVariants:
    @pytest.mark.parametrize("name", ["ended", "stopped", "error"])
    def test_terminal_events_restore(self, name):
        ctx = _ctx(C.STATE_DORMANT)
        ctx.sm.transition(C.STATE_AWAKENING, "playback start")
        _terminal(ctx, name)
        assert ctx.sm.state == C.STATE_DORMANT

    @pytest.mark.parametrize("name", ["playing", "loop_boundary"])
    def test_non_terminal_events_do_not_restore(self, name):
        ctx = _ctx(C.STATE_DORMANT)
        ctx.sm.transition(C.STATE_AWAKENING, "playback start")
        _terminal(ctx, name)
        assert ctx.sm.state == C.STATE_AWAKENING


# ---------------------------------------------------------------------------
# guard rails — restore is a no-op outside the orphaned combination
# ---------------------------------------------------------------------------

class TestGuardRails:
    def test_already_dormant_is_noop(self):
        ctx = _ctx(C.STATE_DORMANT)
        _terminal(ctx, "ended")
        assert ctx.sm.state == C.STATE_DORMANT

    def test_idle_state_untouched(self):
        """A mid-experience IDLE is a director-owned state — never
        demoted by a media event."""
        ctx = _ctx(C.STATE_IDLE)
        _terminal(ctx, "ended")
        assert ctx.sm.state == C.STATE_IDLE

    def test_ten_consecutive_cycles(self):
        """T09 — the orphaned combination must never survive a cycle."""
        ctx = _ctx(C.STATE_DORMANT)
        for gen in range(1, 11):
            ctx.media.tracker.generation = gen
            ctx.sm.transition(C.STATE_AWAKENING, "playback start")
            _terminal(ctx, "ended", gen=gen)
            assert ctx.sm.state == C.STATE_DORMANT
