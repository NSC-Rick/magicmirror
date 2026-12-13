"""Rehearsal Mode — deterministic in-process experience simulation.

Runs the REAL ExperienceDirector against SimulatedSubsystem adapters on
an injected monotonic clock. No live hardware path exists here: rehearsal
can never touch a device adapter, and every subsystem is labeled
simulated. Sessions are in-memory (not persisted).
"""

import uuid
from types import SimpleNamespace

from runtime.audio_engine import AudioEngine, SimAudioBackend
from runtime.event_manager import EventManager
from runtime.experience_director import (
    ExperienceDirector, SimulatedSubsystem)
from runtime.subsystems import AudioSubsystem


class _RehearsalAssets:
    """Every referenced asset resolves to a sim:// URI so audio cues
    play deterministically without files (validated at publish)."""
    def get(self, asset_id):
        return {}
    def path_for(self, asset_id):
        return f"sim://{asset_id}" if asset_id else None
    def list(self):
        return []


class RehearsalSession:
    def __init__(self, definition, scene_id=None, unavailable=None,
                 rng_seed=1):
        self.id = uuid.uuid4().hex[:10]
        self.clock = 0.0                          # fake monotonic seconds
        self.paused = False
        self.events = EventManager(capacity=600)  # bounded ring, no file
        self.subs = {n: SimulatedSubsystem(n)
                     for n in ("media", "lighting", "voice", "physical")}
        for s in self.subs.values():
            s.set_clock(lambda: self.clock)
        # Real AudioEngine on the injected clock — rehearsal shows true
        # bus allocation/ducking/fades while remaining fully simulated.
        self.audio = AudioEngine(
            SimAudioBackend(now=lambda: self.clock),
            on_event=lambda t, m, d=None: self.events.log(
                t, m, data=d or {}, source="audio"),
            now=lambda: self.clock,
            config={"rng_seed": rng_seed}, auto_thread=False)
        self.subs["audio"] = AudioSubsystem(
            SimpleNamespace(assets=_RehearsalAssets(), audio=self.audio,
                            audio_presets={}, resolve_unknown=True))
        # Real InteractionEngine on the injected clock + sim provider —
        # arm/await sessions and suppression behave exactly as shipped;
        # tests drive detection via provider.feed() or injected
        # interaction.* events (both reach the same transitions).
        from runtime.interaction import InteractionEngine
        from runtime.subsystems import InteractionSubsystem
        self.interaction = InteractionEngine(
            cfg={"provider": "simulated"},
            events_log=self.events,
            on_director_event=lambda e: self.director.handle_event(e),
            playback_active=lambda: bool(self.audio._instances),
            now=lambda: self.clock, auto_tick=False)
        self.interaction.provider._stop.set()
        # Real SpeechEngine on the injected clock + sim provider — the
        # interaction session (classified response branching) rehearses
        # exactly as shipped; transcripts inject via provider.feed_final.
        from runtime.speech import (SpeechEngine,
                                    SimulatedSpeechProvider)
        self.speech = SpeechEngine(
            provider=SimulatedSpeechProvider({"provider": "simulated"}),
            cfg={"provider": "simulated", "mode": "armed"},
            events_log=self.events,
            playback_active=lambda: bool(self.audio._instances),
            experience_active=lambda: bool(
                getattr(self, "director", None)
                and self.director._exec is not None),
            now=lambda: self.clock, auto_tick=False)
        self.subs["interaction"] = InteractionSubsystem(
            SimpleNamespace(interaction=self.interaction,
                            speech=self.speech))
        for n in unavailable or []:
            if n == "audio":
                self.audio.backend._available = False
            elif n in self.subs:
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
        self.audio.pump()
        self.interaction.tick()
        self.director.tick()
        return self.director.snapshot()

    def inject(self, evt):
        r = self.director.handle_event(evt)
        etype = (evt or {}).get("type") or ""
        # adapter-completion parity: the real runtime learns playback
        # completion from the media tracker / audio engine; in
        # rehearsal the injected terminal event IS that observation —
        # release adapter-tracked cues waiting on it
        domain = {"playback_completed": "media",
                  "playback_stopped": "media",
                  "playback_failed": "media",
                  "audio_completed": "audio",
                  "audio_stopped": "audio",
                  "audio_failed": "audio"}.get(etype)
        sub = self.subs.get(domain) if domain else None
        if sub is not None and hasattr(sub, "signal"):
            sub.signal(etype)
            self.director.tick()
        return r

    def set_available(self, name, available):
        if name == "audio":
            self.audio.backend._available = available
        elif name in self.subs:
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
