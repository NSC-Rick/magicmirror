"""Explicit runtime state machine.

Thread-safe transitions validated against shared.constants.TRANSITIONS,
with optional per-state timeouts, listeners, interruption and recovery.
"""

import threading
import time
from datetime import datetime, timezone

from shared import constants as C


class InvalidTransition(Exception):
    pass


class StateMachine:
    def __init__(self, timeouts=None, on_transition=None):
        self._state = C.STATE_INITIALIZING
        self._lock = threading.RLock()
        self._timeouts = timeouts or {}
        self._on_transition = on_transition
        self._timer = None
        self.state_since = time.time()
        self.context = {}  # e.g. {"current_asset": ..., "experience_id": ...}

    @property
    def state(self):
        with self._lock:
            return self._state

    def can(self, target):
        return target in C.TRANSITIONS.get(self._state, [])

    def transition(self, target, reason=""):
        """Move to `target` if legal; raise InvalidTransition otherwise."""
        with self._lock:
            allowed = C.TRANSITIONS.get(self._state, [])
            if target not in allowed:
                raise InvalidTransition(
                    f"cannot transition {self._state} -> {target}")
            self._enter(target, reason)

    def force(self, target, reason=""):
        """Recovery path — used for black/dormant and error recovery."""
        with self._lock:
            if target not in C.RUNTIME_STATES:
                raise InvalidTransition(f"unknown state {target}")
            self._enter(target, reason or "forced")

    def _enter(self, target, reason):
        self._cancel_timer()
        prev = self._state
        self._state = target
        self.state_since = time.time()
        if self._on_transition:
            try:
                self._on_transition(prev, target, reason)
            except Exception:
                pass
        self._arm_timer(target)

    def _arm_timer(self, state):
        cfg = self._timeouts.get(state)
        if not cfg:
            return
        secs = cfg.get("seconds", 0)
        to = cfg.get("to")
        if secs <= 0 or not to:
            return
        def fire():
            with self._lock:
                if self._state != state:
                    return
                try:
                    self._enter(to, f"timeout after {secs}s")
                except InvalidTransition:
                    self._enter(C.STATE_DORMANT, "timeout fallback")
        self._timer = threading.Timer(secs, fire)
        self._timer.daemon = True
        self._timer.start()

    def _cancel_timer(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def snapshot(self):
        with self._lock:
            return {
                "state": self._state,
                "state_since_sec": round(time.time() - self.state_since, 1),
                **self.context,
            }
