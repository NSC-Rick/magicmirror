import time

import pytest

from runtime.state_machine import StateMachine, InvalidTransition
from shared import constants as C


def make():
    sm = StateMachine(timeouts={})
    sm.transition(C.STATE_DORMANT)
    return sm


def test_valid_transitions():
    sm = make()
    sm.transition(C.STATE_AWAKENING)
    sm.transition(C.STATE_GREETING)
    sm.transition(C.STATE_LISTENING)
    sm.transition(C.STATE_THINKING)
    sm.transition(C.STATE_SPEAKING)
    sm.transition(C.STATE_DEPARTING)
    sm.transition(C.STATE_DORMANT)
    assert sm.state == C.STATE_DORMANT


def test_invalid_transition_rejected():
    sm = make()
    with pytest.raises(InvalidTransition):
        sm.transition(C.STATE_SPEAKING)  # can't jump dormant->speaking
    assert sm.state == C.STATE_DORMANT


def test_error_reachable_from_anywhere():
    sm = make()
    sm.transition(C.STATE_ERROR)
    assert sm.state == C.STATE_ERROR
    sm.transition(C.STATE_DORMANT)  # recovery


def test_force_recovery():
    sm = make()
    sm.transition(C.STATE_AWAKENING)
    sm.force(C.STATE_DORMANT)
    assert sm.state == C.STATE_DORMANT


def test_state_timeout_auto_transition():
    sm = StateMachine(timeouts={
        "IDLE": {"seconds": 0.2, "to": "DEPARTING"}})
    sm.transition(C.STATE_DORMANT)
    sm.transition(C.STATE_AWAKENING)
    sm.transition(C.STATE_IDLE)
    time.sleep(0.4)
    assert sm.state in (C.STATE_DEPARTING, C.STATE_DORMANT)


def test_timeout_cancelled_on_transition():
    sm = StateMachine(timeouts={
        "IDLE": {"seconds": 0.2, "to": "DEPARTING"}})
    sm.transition(C.STATE_DORMANT)
    sm.transition(C.STATE_AWAKENING)
    sm.transition(C.STATE_IDLE)
    sm.transition(C.STATE_LISTENING)  # leave before timeout
    time.sleep(0.4)
    assert sm.state == C.STATE_LISTENING


def test_transition_listener():
    seen = []
    sm = StateMachine(timeouts={},
                      on_transition=lambda a, b, r: seen.append((a, b)))
    sm.transition(C.STATE_DORMANT)
    sm.transition(C.STATE_AWAKENING)
    assert seen == [(C.STATE_INITIALIZING, C.STATE_DORMANT),
                    (C.STATE_DORMANT, C.STATE_AWAKENING)]


def test_all_states_defined_have_transitions():
    for s in C.RUNTIME_STATES:
        assert s in C.TRANSITIONS, f"{s} missing transition rules"
