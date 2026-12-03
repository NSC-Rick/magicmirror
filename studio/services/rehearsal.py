"""Rehearsal Mode — deterministic in-process experience simulation.

Runs the REAL ExperienceDirector against SimulatedSubsystem adapters on
an injected monotonic clock. No live hardware path exists here: rehearsal
can never touch a device adapter, and every subsystem is labeled
simulated. Sessions are in-memory (not persisted).
"""

import uuid

from runtime.event_manager import EventManager
from runtime.experience_director import (
    ExperienceDirector, SimulatedSubsystem)


class RehearsalSession:
    def __init__(self, definition, scene_id=None, unavailable=None,
                 rng_seed=1):
        self.id = uuid.uuid4().hex[:10]
        self.clock = 0.0                          # fake monotonic seconds
        self.paused = False
        self.events = EventManager(capacity=600)  # bounded ring, no file
        self.subs = {n: SimulatedSubsystem(n)
                     for n in ("media", "lighting", "audio", "voice",
                               "physical")}
        for s in self.subs.values():
            s.set_clock(lambda: self.clock)
        for n in unavailable or []:
            if n in self.subs:
                self.subs[n]._unavailable = True
        self.director = ExperienceDirector(
            self.subs, self.events, now=lambda: self.clock,
            device_id="rehearsal", rng_seed=rng_seed, auto_thread=False)
        self.director.deploy(definition)
        self.definition = definition
        self.start_scene = scene_id

    def start(self):
        return self.director.start(
            self.definition["experience"]["id"],
            scene_id=self.start_scene)

    def tick(self, dt_ms=100):
        """Advance simulated time; pump the director. Paused = frozen."""
        if self.paused:
            return self.director.snapshot()
        self.clock += dt_ms / 1000.0
        self.director.tick()
        return self.director.snapshot()

    def inject(self, evt):
        return self.director.handle_event(evt)

    def set_available(self, name, available):
        if name in self.subs:
            self.subs[name]._unavailable = not available

    def log(self, limit=200, severity=None, etype=None):
        evts = self.events.list(limit)
        if etype:
            evts = [e for e in evts if e.get("event_type") == etype]
        if severity:
            order = {"debug": 0, "info": 1, "warning": 2,
                     "error": 3, "critical": 4}
            evts = [e for e in evts
                    if order.get(e.get("severity", "info"), 1)
                    >= order.get(severity, 0)]
        return evts


class RehearsalManager:
    def __init__(self):
        self.sessions = {}

    def create(self, definition, scene_id=None, unavailable=None,
               rng_seed=1):
        s = RehearsalSession(definition, scene_id=scene_id,
                             unavailable=unavailable, rng_seed=rng_seed)
        self.sessions[s.id] = s
        return s

    def get(self, sid):
        return self.sessions.get(sid)

    def close(self, sid):
        s = self.sessions.pop(sid, None)
        if s:
            s.director.shutdown()


manager = RehearsalManager()
