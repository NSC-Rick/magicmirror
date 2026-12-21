"""Runtime AudioEngine — first-class layered audio for Magic Mirror.
Logical buses (independent of physical outputs):
    master | character_voice | character_media | ambience |
    sound_effects | music

Pluggable backends:
    MixerAudioBackend — real playback via the unified PCM mixer
                        (runtime/audio_mixer.py — the commissioned
                        PoC A/B2 architecture: ONE aplay child owns
                        the single ALSA stream; every concurrent
                        libVLC/dmix route is silent on this hardware)
                       (one per concurrent instance; WAV/MP3/OGG/etc.
                       — same engine the video pipeline already uses).
    SimAudioBackend  — deterministic simulated backend: records
                       commands, honors durations on an injectable
                       clock, emits completion events. Clearly labeled
                       simulated; used in tests, rehearsal and when no
                       audio hardware/output is present.

The engine computes effective output level per instance:
    master% * bus% * duck% * instance_gain%  (then output ceiling)
Fades and duck attack/release are ramped in pump() steps — nothing
sleeps in request handlers or orchestration callbacks.

Events are emitted through on_event(etype, data): audio_started,
audio_completed, audio_failed, audio_stopped, audio_ducked,
audio_restored. Callers route these into the event log and the
Experience Director.
"""

import itertools
import logging
import os
import random
import shutil
import threading
import time
from collections import deque

from shared import constants as C

log = logging.getLogger(__name__)

INST_STATES = ("starting", "playing", "paused", "fading_out",
               "completed", "stopped", "failed")

# Per-bus default concurrency ceilings (anti pile-up; spec §14).
BUS_CONCURRENCY = {
    C.AUDIO_BUS_VOICE: 1,
    # 2, not 1: a queued transition holds the outgoing clip's inst +
    # the gated next attach — only ONE produces audible PCM at a time
    # (the follow source stays gated until the TransSeq arms it after
    # the outgoing dialogue finishes — PoC C, no overlap).
    C.AUDIO_BUS_MEDIA: 2,
    C.AUDIO_BUS_AMBIENCE: 2,
    C.AUDIO_BUS_SFX: 4,
    C.AUDIO_BUS_MUSIC: 1,
    C.AUDIO_BUS_MASTER: 8,
}


class AudioError(Exception):
    pass


class AudioInstance:
    """One logical playback instance owned by the engine."""

    _ids = itertools.count(1)

    def __init__(self, bus, source, **kw):
        self.id = f"a{next(self._ids):04d}"
        self.bus = bus
        self.source = source                # path or URI handed to backend
        self.asset_id = kw.get("asset_id")
        self.label = kw.get("label") or self.asset_id or source
        self.loop = bool(kw.get("loop"))
        self.gain = int(kw.get("gain", 100))        # cue/instance gain %
        self.priority = int(kw.get("priority", 0))
        self.exec_id = kw.get("exec_id")            # experience correlation
        self.owner = kw.get("owner")                # cue id / "manual"
        # media-embedded stream (AvLink attach) — evidence belongs to
        # the owning playback's report, never a standalone audio exec
        self.embedded = bool(kw.get("embedded"))
        self.dialogue = bool(kw.get("dialogue"))    # duck trigger marker
        # Whether this sounding instance suppresses guest detection
        # (interaction arm / speech recognition). None -> derived:
        # declared dialogue or the voice bus suppresses; ambience,
        # music, sfx and non-dialogue media audio do NOT — a listening
        # loop must not hold the microphone closed.
        self.suppress_detection = kw.get("suppress_detection")
        if self.suppress_detection is None:
            self.suppress_detection = \
                self.dialogue or bus == C.AUDIO_BUS_VOICE
        self.duration_s = kw.get("duration_s")      # for sim completion
        self.fade_in_ms = int(kw.get("fade_in_ms") or 0)
        # Media-embedded audio (PoC B2): armed=False gates PCM to
        # silence until the video player reports Playing; a positive
        # embedded start_time becomes prepended silence frames so
        # original media timing is preserved.
        self.armed = bool(kw.get("armed", True))
        self.start_offset_s = float(kw.get("start_offset_s") or 0.0)
        self.expected_frames = kw.get("expected_frames")
        self.state = "starting"
        self.handle = None
        self.started_at = 0.0
        # ramp bookkeeping: {"from": pct, "to": pct, "t0": s, "ms": int}
        self.ramp = None


class AudioBackend:
    """Backend contract — nonblocking command surface."""
    name = "backend"
    simulated = False

    def available(self):
        return True

    def output_devices(self):
        return []

    def start(self, inst, volume_pct):
        """Begin playback of inst.source at volume_pct (0-100 effective).
        Returns a backend handle or raises AudioError."""
        raise NotImplementedError

    def stop(self, inst):
        pass

    def pause(self, inst):
        pass

    def resume(self, inst):
        pass

    def set_volume(self, inst, pct):
        pass

    def is_done(self, inst):
        """True when playback finished naturally; None = can't report."""
        return None

    def shutdown(self):
        pass


class SimAudioBackend(AudioBackend):
    """Recording simulated backend — deterministic, no hardware.
    Completion is driven by pump(): instances with duration_s end at
    started_at + duration_s; unknown duration stays playing until
    stopped (matches a looping/ambient source)."""

    name = "simulated"
    simulated = True

    def __init__(self, now=None, available=True):
        self._now = now or time.monotonic
        self._available = available
        self.commands = []                  # [(op, inst_id, arg)]
        self.fail_next = False              # test hook
        self._insts = {}                    # inst.id -> inst

    def available(self):
        return self._available

    def output_devices(self):
        return ["simulated-output"]

    def start(self, inst, volume_pct):
        if self.fail_next:
            self.fail_next = False
            raise AudioError("injected backend failure")
        inst._sim_end = (self._now() + inst.duration_s
                         if inst.duration_s else None)
        inst._sim_vol = volume_pct
        self._insts[inst.id] = inst
        self.commands.append(("start", inst.id, volume_pct))
        return inst.id

    def stop(self, inst):
        self._insts.pop(inst.id, None)
        self.commands.append(("stop", inst.id, None))

    def pause(self, inst):
        inst._sim_paused_at = self._now()
        self.commands.append(("pause", inst.id, None))

    def resume(self, inst):
        paused = inst.__dict__.pop("_sim_paused_at", None)
        if paused is not None and inst._sim_end is not None:
            inst._sim_end += self._now() - paused
        self.commands.append(("resume", inst.id, None))

    def set_volume(self, inst, pct):
        inst._sim_vol = pct
        self.commands.append(("volume", inst.id, pct))

    def is_done(self, inst):
        end = getattr(inst, "_sim_end", None)
        if end is None:
            return None
        return self._now() >= end

    def shutdown(self):
        self._insts.clear()
        self.commands.append(("shutdown", None, None))


class MixerAudioBackend(AudioBackend):
    """Real playback via the unified PCM mixer — the physically
    commissioned architecture (poc-c-accepted). A single aplay child
    owns the one ALSA stream for the process lifetime; every cue is an
    ffmpeg/wave-decoded MixSource summed in the NumPy frame loop.

    The concurrent-libVLC/dmix backend this replaces was proven silent
    on the commissioned hardware (every multi-client route fails);
    mixing in-process is the ONLY working multi-source route.

    inst.handle holds the MixSource. armed/start_offset_s come from the
    AV link (PoC B2): media-embedded sources start gated and
    offset-compensated; regular cues are armed at construction.
    """

    name = "mixer"
    simulated = False
    _aout = "alsa"                       # snapshot compat key

    def __init__(self, output_device=None, output_factory=None,
                 device_resolver=None, commissioned=False):
        from . import audio_mixer
        self._am = audio_mixer
        missing = self.deps_missing()
        if output_factory is None and missing:
            raise AudioError(
                "unified mixer dependencies missing: "
                + ", ".join(missing))
        self.mixer = audio_mixer.Mixer(
            device=output_device, output_factory=output_factory,
            device_resolver=device_resolver,
            commissioned=commissioned)
        self._device = output_device
        self._commissioned = bool(commissioned)
        # Open the output at init: the mixer owns the stream for the
        # process lifetime, and a dead device surfaces at readiness
        # time — not at first play.
        self.mixer.start()

    @staticmethod
    def deps_missing():
        """Mandatory production deps for the real backend. Missing
        entries must produce an explicit failed/degraded readiness —
        never a silent simulated fallback."""
        from . import audio_mixer
        out = []
        if shutil.which("aplay") is None:
            out.append("aplay (alsa-utils)")
        if shutil.which("ffmpeg") is None:
            out.append("ffmpeg")
        if audio_mixer.np is None:
            out.append("numpy")
        return out

    def available(self):
        out = self.mixer.out
        return out is not None and out.alive()

    def output_devices(self):
        dev = getattr(self.mixer, "device", self._device)
        if dev:
            return [dev]
        return ["unresolved" if self._commissioned else "default"]

    def pcm_holders(self):
        """PIDs holding /dev/snd/pcm* — expected {aplay child}: the
        single-owner invariant made observable."""
        return self._am.pcm_holders()

    def mixer_snapshot(self):
        return self.mixer.snapshot()

    def start(self, inst, volume_pct):
        src = inst.source
        if isinstance(src, str) and "://" not in src and \
                not os.path.exists(src):
            raise AudioError(f"missing source {src}")
        source = self._am.MixSource(
            src, inst.bus, vol=max(0.0, float(volume_pct)) / 100.0,
            loop=inst.loop, armed=inst.armed,
            start_offset_s=inst.start_offset_s)
        if inst.expected_frames:
            source.expected_frames = int(inst.expected_frames)
        self.mixer.add(source)
        return source

    def stop(self, inst):
        src = inst.handle
        if src is None:
            return
        # Cancel → the loop drains the bounded buffered tail (≤200 ms)
        # and transitions the source to finished — no output click.
        src.cancel()

    def pause(self, inst):
        src = inst.handle
        if src is not None:
            # Silence without consuming the buffer — logical position,
            # decoded-ahead audio and the AV relationship are preserved
            # for resume (no discarded dialogue, no drift).
            src.state = "paused"

    def resume(self, inst):
        src = inst.handle
        if src is not None and src.state == "paused":
            src.state = "playing"

    def set_volume(self, inst, pct):
        src = inst.handle
        if src is not None:
            self.mixer.set_gain(src.id, max(0.0, float(pct)) / 100.0)

    def is_done(self, inst):
        src = inst.handle
        if src is None:
            return None
        if src.state == "finished":
            return True
        # Finished sources are moved out of the active map; a source
        # that just EOF'd is caught by eof+drained before the loop pops.
        if self.mixer.get(src.id) is None:
            return True
        return bool(src.eof and not src.buf) or None

    def shutdown(self):
        try:
            self.mixer.finish()
        except Exception:
            pass


# ------------------------------------------------------------------ engine
class AudioEngine:
    """Bus mixer + orchestration-facing command surface.

    duck_policy: {"enabled": bool, "trigger_buses": [bus...],
        "targets": [bus...], "amount_pct": int, "attack_ms": int,
        "release_ms": int}
    """

    def __init__(self, backend, on_event=None, now=None, config=None,
                 media_volume_cb=None, persist_cb=None, auto_thread=True):
        self.backend = backend
        self.on_event = on_event or (lambda *_: None)
        self.now = now or time.monotonic
        cfg = dict(config or {})
        self.name = backend.name
        self.simulated = backend.simulated
        self.master = {"volume": int(cfg.get("master_volume",
                                            C.AUDIO_DEFAULT_MASTER)),
                       "muted": bool(cfg.get("master_muted", False))}
        self.ceiling = int(cfg.get("max_output", C.AUDIO_MAX_OUTPUT))
        # Lip-sync compensation for predecoded embedded-media audio
        # (video leads audio by this many ms). Commissioned per
        # hardware — persisted in .audio.json with the mixer state.
        self.av_sync_ms = int(cfg.get("av_sync_ms") or 0)
        # Sink-queue backlog cap (long-uptime AV-sync fix, R0115-R0117):
        # the aplay stream is app-clock paced while the USB codec
        # drains on its own clock — divergence accumulates as queued
        # PCM (~1 s late after ~5 h idle). >0 = the mixer withholds
        # GENERATED idle silence once the queue exceeds the cap;
        # authored frames are always written. Config default 40 ms;
        # deliberately NOT persisted — rollback = config 0 or the
        # live /audio/queue_cap endpoint.
        self.sink_queue_cap_ms = float(
            cfg.get("sink_queue_cap_ms") or 0)
        mixer = getattr(self.backend, "mixer", None)
        if mixer is not None:
            mixer.sink_queue_cap_ms = self.sink_queue_cap_ms
        # Bus seed may come from config.yaml or a persisted mixer file;
        # invalid values clamp to deterministic defaults.
        saved_buses = cfg.get("buses") or {}
        self.buses = {}
        for b in C.AUDIO_BUSES:
            if b == C.AUDIO_BUS_MASTER:
                continue
            sb = saved_buses.get(b) or {}
            try:
                vol = max(0, min(100, int(sb.get("volume", 80))))
            except (TypeError, ValueError):
                vol = 80
            self.buses[b] = {"volume": vol,
                             "muted": bool(sb.get("muted", False)),
                             "soloed": bool(sb.get("soloed", False))}
        self.duck_policy = dict(cfg.get("ducking") or {
            "enabled": True,
            "trigger_buses": [C.AUDIO_BUS_VOICE],
            "targets": list(C.AUDIO_DUCKABLE_BUSES),
            "amount_pct": 60, "attack_ms": 150, "release_ms": 400,
        })
        self._instances = {}
        self._groups = {}                   # name -> [asset_id|path]
        self._rng = random.Random(cfg.get("rng_seed"))
        self._lock = threading.RLock()
        self._duck_active = set()           # inst ids currently ducking
        self._duck_holds = {}               # key -> source bus | None:
                                            # manual duck sources (video
                                            # dialogue, operator holds)
        self._bus_duck_pct = {}             # bus -> current duck ramp pct
        self._stop = threading.Event()
        self._thread = None
        self._media_cb = media_volume_cb    # character_media -> video vol
        self._media_pushed = None           # last pct sent to the player
        self._persist_cb = persist_cb       # mixer-state save hook
        # Outbound events queue here while _lock is held and are
        # delivered by _flush_events AFTER the lock is released —
        # a listener calls into the director (audio_completed →
        # handle_event → director._lock); delivering while _lock is
        # held is the commissioned lock-inversion deadlock.
        self._evt_backlog = deque()
        self._last_pump = 0.0            # pump-progress heartbeat —
                                         # a wedged pump freezes it
        if auto_thread:
            self._ensure_thread()

    # ------------------------------------------------------------ events
    def _emit(self, etype, message, data=None, inst=None):
        """Queue an outbound event — NEVER delivers inline. on_event
        crosses into the director (handle_event → director._lock), so a
        synchronous call under _lock deadlocks against a director-
        thread play() waiting on _lock. The queue is flushed by
        _flush_events once the producing lock section ends."""
        payload = dict(data or {})
        if inst is not None:
            payload.update({"instance": inst.id, "bus": inst.bus,
                            "asset_id": inst.asset_id,
                            "exec_id": inst.exec_id,
                            "owner": inst.owner,
                            "embedded": inst.embedded,
                            "loop": inst.loop})
        self._evt_backlog.append((etype, message, payload))

    def _flush_events(self):
        """Deliver queued events FIFO, OUTSIDE _lock. Called at the end
        of every locked section that can emit (pump/play/stop/
        safe_state); a missed path is still flushed by the next pump
        iteration — delayed ≤50ms, never lost."""
        while True:
            try:
                etype, message, payload = self._evt_backlog.popleft()
            except IndexError:
                return
            try:
                self.on_event(etype, message, payload)
            except Exception:
                log.exception("audio event callback failed")

    # ------------------------------------------------------------- pump
    def _ensure_thread(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="audio-engine", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.wait(0.05):
            try:
                self._last_pump = time.monotonic()   # progress heartbeat
                self.pump()                          # for health stalls
            except Exception:
                log.exception("audio pump error")

    def pump(self):
        """Advance ramps/ducking, poll completions, emit events.
        Drives everything — call it on an injected clock in tests."""
        now = self.now()
        with self._lock:
            for inst in list(self._instances.values()):
                if inst.state in ("completed", "stopped", "failed"):
                    continue
                # natural completion
                if self.backend.is_done(inst):
                    self._finish(inst, "completed")
                    continue
                # ramp progression (fade-in / fade-out / duck handled
                # at bus level below)
                if inst.ramp:
                    self._step_ramp(inst, now)
            self._apply_ducking(now)
            # Media-bus effective volume converges to the mixer state —
            # covers duck ramps on character_media and keeps the player
            # level current for media started later.
            self._push_media_volume()
        self._flush_events()    # events leave only after _lock is free

    def _step_ramp(self, inst, now):
        r = inst.ramp
        t = min(1.0, (now - r["t0"]) * 1000.0 / max(r["ms"], 1))
        inst.cur_vol = r["from"] + (r["to"] - r["from"]) * t
        self.backend.set_volume(inst, inst.cur_vol)
        if t >= 1.0:
            end_state = r.get("end_state")
            inst.ramp = None
            inst.effective_override = None
            if end_state == "stopped":
                self._finish(inst, "stopped")

    # ------------------------------------------------------------ levels
    def _duck_pct(self, bus):
        return self._bus_duck_pct.get(bus, 0.0)

    def _solo_active(self):
        return any(b.get("soloed") for b in self.buses.values())

    def _audible(self, bus):
        """Mute + solo gate for a bus (master is never solo-gated)."""
        if bus == C.AUDIO_BUS_MASTER:
            return not self.master["muted"]
        b = self.buses[bus]
        if b["muted"]:
            return False
        if self._solo_active() and not b.get("soloed"):
            return False
        return True

    def effective_volume(self, inst):
        """master * bus * duck * instance gain, ceiling-capped."""
        if self.master["muted"] or not self._audible(inst.bus):
            return 0
        bus_v = self.buses[inst.bus]["volume"]
        duck = 1.0 - self._duck_pct(inst.bus) / 100.0
        v = (self.master["volume"] * bus_v * duck * inst.gain) / 1e4
        return min(self.ceiling, max(0, v))

    def _media_effective(self):
        """Bus-level media-player volume (embedded video audio) in %.
        v0.6.2: this was previously computed ONLY when a standalone
        audio-file instance sat on character_media — video playback has
        no such instance, so mixer changes never reached the content
        player. It also divided by 1e4 (yielding 0..1 into a 0-100
        setter, i.e. ~mute). Bus-level result is 0-100."""
        if self.master["muted"] or not self._audible(C.AUDIO_BUS_MEDIA):
            return 0
        duck = 1.0 - self._duck_pct(C.AUDIO_BUS_MEDIA) / 100.0
        v = (self.master["volume"]
             * self.buses[C.AUDIO_BUS_MEDIA]["volume"] * duck) / 1e2
        return min(self.ceiling, max(0, round(v)))

    def _push_media_volume(self):
        """Push the media-bus effective volume to the content player —
        value-diffed so pump()/reapply can call it freely. Keeps the
        persistent player at the current level, so media started later
        inherits the live mixer state."""
        if not self._media_cb:
            return
        v = self._media_effective()
        if v == self._media_pushed:
            return
        self._media_pushed = v
        try:
            self._media_cb(v)
        except Exception:
            pass

    def _push_volume(self, inst):
        v = inst.effective_override \
            if getattr(inst, "effective_override", None) is not None \
            else self.effective_volume(inst)
        inst.cur_vol = v
        self.backend.set_volume(inst, v)
        if inst.bus == C.AUDIO_BUS_MEDIA:
            self._push_media_volume()

    # ------------------------------------------------------------ ducking
    def _duck_source_buses(self):
        """Buses that currently trigger ducking. A source is listed by
        the bus it lives on; a bus=None hold is an anonymous operator
        source that ducks every target."""
        trig = set(self.duck_policy.get("trigger_buses") or [])
        return ([i.bus for i in self._instances.values()
                 if i.state == "playing" and
                 (i.bus in trig or i.dialogue)] +
                list(self._duck_holds.values()))

    def duck_hold(self, key, bus=None):
        """Manual duck source — e.g. embedded dialogue in a video cue.
        Ref-counted by key; released via duck_release. `bus` marks the
        source's own bus: a source never ducks its own bus (a dialogue
        clip must not mute itself) while every other target ducks."""
        self._duck_holds[key] = bus

    def duck_release(self, key):
        self._duck_holds.pop(key, None)

    def duck_release_all(self):
        """Drop every manual hold — abort/e-stop/safe-state cleanup so
        duck state can never leak into the next experience or play."""
        self._duck_holds.clear()

    def _apply_ducking(self, now):
        if not self.duck_policy.get("enabled", True):
            targets = []
        else:
            targets = self.duck_policy.get("targets") or []
        sources = self._duck_source_buses()
        amount = int(self.duck_policy.get("amount_pct", 60))
        attack = max(1, int(self.duck_policy.get("attack_ms", 150)))
        release = max(1, int(self.duck_policy.get("release_ms", 400)))
        for bus in targets:
            # Source-aware: a source ducks every target EXCEPT its own
            # bus (None = anonymous operator source, ducks all).
            active = any(src != bus for src in sources)
            cur = self._bus_duck_pct.get(bus, 0.0)
            goal = amount if active else 0.0
            if goal == cur:
                continue
            span = attack if goal > cur else release
            step = (now - self.__dict__.setdefault("_duck_t", now)) \
                * 1000.0 / span * (goal - cur)
            nxt = goal if (goal - cur) * (cur + step - goal) >= 0 \
                else cur + step
            nxt = min(amount, max(0.0, nxt))
            if nxt != cur:
                self._bus_duck_pct[bus] = nxt
                for inst in self._instances.values():
                    if inst.bus == bus and inst.state == "playing":
                        self._push_volume(inst)
                if nxt in (0.0, amount):
                    self._emit(
                        "audio_ducked" if nxt == amount
                        else "audio_restored",
                        f"{bus} {'ducked' if nxt == amount else 'restored'}",
                        {"bus": bus, "duck_pct": nxt})
        self._duck_t = now

    # ------------------------------------------------------------- play
    def register_group(self, name, members):
        """Define/replace a randomized sound group (asset ids or paths)."""
        self._groups[name] = list(members or [])

    def groups(self):
        return {k: list(v) for k, v in self._groups.items()}

    def play(self, source=None, bus=C.AUDIO_BUS_SFX, asset_id=None,
             loop=False, gain=100, duration_s=None, fade_in_ms=0,
             dialogue=False, priority=0, exec_id=None, owner=None,
             group=None, on_missing="fail", armed=True,
             start_offset_s=0.0, expected_frames=None,
             suppress_detection=None, embedded=False):
        """Start an instance. Returns the instance (or raises AudioError).
        armed/start_offset_s/expected_frames are the media-embedded
        (PoC B2) controls — ignored by backends that do not gate."""
        with self._lock:
            if not self.backend.available():
                raise AudioError("audio backend unavailable")
            if group:
                members = self._groups.get(group)
                if not members:
                    raise AudioError(f"unknown group '{group}'")
                pick = self._rng.choice(members)
                if isinstance(pick, dict):
                    asset_id = pick.get("asset_id") or asset_id
                    source = pick.get("path") or source
                else:
                    asset_id = pick
                    source = source or pick
            if not source:
                raise AudioError(f"no source for {asset_id or group}")
            inst = AudioInstance(
                bus, source, asset_id=asset_id, loop=loop, gain=gain,
                duration_s=duration_s, fade_in_ms=fade_in_ms,
                dialogue=dialogue, priority=priority, exec_id=exec_id,
                owner=owner, armed=armed, start_offset_s=start_offset_s,
                expected_frames=expected_frames,
                suppress_detection=suppress_detection,
                embedded=embedded)
            self._enforce_concurrency(inst)
            start_vol = 0 if inst.fade_in_ms else \
                self.effective_volume(inst)
            inst.handle = self.backend.start(inst, start_vol)
            inst.state = "playing"
            inst.started_at = self.now()
            self._instances[inst.id] = inst
            if inst.fade_in_ms:
                inst.ramp = {"from": 0.0, "to": self.effective_volume(inst),
                             "t0": inst.started_at, "ms": inst.fade_in_ms}
            self._emit("audio_started", f"{inst.label} on {bus}",
                       {"loop": loop}, inst=inst)
        self._flush_events()
        return inst

    def _enforce_concurrency(self, inst):
        limit = BUS_CONCURRENCY.get(inst.bus, 4)
        peers = [i for i in self._instances.values()
                 if i.bus == inst.bus and i.state == "playing"]
        if len(peers) < limit:
            return
        # steal the lowest-priority, then oldest, peer
        victim = min(peers, key=lambda i: (i.priority, i.started_at))
        if victim.priority > inst.priority:
            raise AudioError(f"bus '{inst.bus}' at concurrency limit")
        self._finish(victim, "stopped",
                     why="superseded by higher-priority cue")

    # --------------------------------------------------------------- ops
    def stop(self, inst_id=None, bus=None, exec_id=None, fade_out_ms=0):
        n = 0
        with self._lock:
            for inst in list(self._instances.values()):
                if inst_id and inst.id != inst_id:
                    continue
                if bus and inst.bus != bus:
                    continue
                if exec_id and inst.exec_id != exec_id:
                    continue
                n += 1
                if fade_out_ms:
                    inst.ramp = {"from": inst.__dict__.get("cur_vol",
                                 self.effective_volume(inst)),
                                 "to": 0.0, "t0": self.now(),
                                 "ms": fade_out_ms, "end_state": "stopped"}
                    inst.state = "fading_out"
                else:
                    self._finish(inst, "stopped")
        self._flush_events()
        return n

    def stop_all(self, exec_id=None):
        return self.stop(exec_id=exec_id)

    def pause(self, inst_id=None, bus=None):
        for inst in self._instances.values():
            if (inst_id and inst.id != inst_id) or \
                    (bus and inst.bus != bus):
                continue
            if inst.state == "playing":
                inst.state = "paused"
                self.backend.pause(inst)

    def resume(self, inst_id=None, bus=None):
        for inst in self._instances.values():
            if (inst_id and inst.id != inst_id) or \
                    (bus and inst.bus != bus):
                continue
            if inst.state == "paused":
                inst.state = "playing"
                self.backend.resume(inst)

    def fade(self, inst_id=None, bus=None, to_pct=0, duration_ms=500,
             stop_at_end=False):
        for inst in self._instances.values():
            if (inst_id and inst.id != inst_id) or \
                    (bus and inst.bus != bus):
                continue
            inst.ramp = {"from": inst.__dict__.get(
                             "cur_vol", self.effective_volume(inst)),
                         "to": max(0, min(100, to_pct)),
                         "t0": self.now(), "ms": duration_ms,
                         "end_state": "stopped" if stop_at_end else None}
            inst.effective_override = inst.ramp["from"]
        return True

    def set_volume(self, bus, pct, persist=True):
        """bus='master' or a logical bus; reapplies to live instances.
        persist=False for transient (cue/experience) changes."""
        with self._lock:
            if bus == C.AUDIO_BUS_MASTER:
                self.master["volume"] = max(0, min(100, int(pct)))
            elif bus in self.buses:
                self.buses[bus]["volume"] = max(0, min(100, int(pct)))
            else:
                raise AudioError(f"unknown bus '{bus}'")
            self._reapply(bus)
        if persist:
            self._persist()

    def set_mute(self, bus, muted, persist=True):
        with self._lock:
            if bus == C.AUDIO_BUS_MASTER:
                self.master["muted"] = bool(muted)
            elif bus in self.buses:
                self.buses[bus]["muted"] = bool(muted)
            else:
                raise AudioError(f"unknown bus '{bus}'")
            self._reapply(bus)
        if persist:
            self._persist()

    def set_solo(self, bus, soloed, persist=True):
        """Solo a bus: every other non-master bus is gated silent."""
        with self._lock:
            if bus == C.AUDIO_BUS_MASTER or bus not in self.buses:
                raise AudioError(f"cannot solo bus '{bus}'")
            self.buses[bus]["soloed"] = bool(soloed)
            self._reapply(None)   # solo gates ALL buses, not just this one
        if persist:
            self._persist()

    def set_ducking(self, policy, persist=True):
        with self._lock:
            self.duck_policy.update(policy or {})
            if not self.duck_policy.get("enabled", True):
                self._bus_duck_pct.clear()
                self._reapply(None)
        if persist:
            self._persist()

    def set_av_sync_ms(self, ms):
        """Lip-sync calibration (Audio Lab): persist the compensation
        so it survives restarts. The AvLink reads the live value via
        ctx.set_av_sync_ms which updates both sides atomically."""
        self.av_sync_ms = max(0, int(ms))
        self._persist()
        return self.av_sync_ms

    def _persist(self):
        """Snapshot mixer state via the runtime's save hook. Fire-and-
        forget — persistence failure must never break playback."""
        if not self._persist_cb:
            return
        try:
            self._persist_cb({
                "master_volume": self.master["volume"],
                "master_muted": self.master["muted"],
                "buses": {b: dict(v) for b, v in self.buses.items()},
                "ducking": dict(self.duck_policy),
                "av_sync_ms": self.av_sync_ms})
        except Exception:
            log.exception("audio mixer persist failed")

    def _reapply(self, bus):
        for inst in self._instances.values():
            if inst.state == "playing" and \
                    (bus in (None, C.AUDIO_BUS_MASTER) or inst.bus == bus):
                self._push_volume(inst)
        self._push_media_volume()

    def _finish(self, inst, outcome, why=None):
        inst.state = outcome
        self._instances.pop(inst.id, None)
        self.backend.stop(inst)
        if inst.bus == C.AUDIO_BUS_MEDIA:
            self._push_media_volume()   # restore bus-level media volume
        etype = {"completed": "audio_completed",
                 "stopped": "audio_stopped",
                 "failed": "audio_failed"}[outcome]
        self._emit(etype, why or f"{inst.label} {outcome}",
                   inst=inst)

    # -------------------------------------------------------------- info
    @staticmethod
    def _pcm_playback_fds():
        """Open PCM playback handles in this process — aggregate truth
        that SOME aout acquired hardware; with zero handles while
        instances report playing, every aout failed (rc.9 defect
        #005: 'Ended' completion lies — the cue was silent)."""
        import os
        try:
            return [os.readlink(f"/proc/self/fd/{f}")
                    for f in os.listdir("/proc/self/fd")
                    if os.path.exists(f"/proc/self/fd/{f}") and
                    os.readlink(f"/proc/self/fd/{f}").startswith(
                        "/dev/snd/pcmC") and
                    os.readlink(f"/proc/self/fd/{f}").endswith("p")]
        except OSError:
            return None

    # -- sink-queue diagnostics (long-uptime AV-sync, P1B/P1C) -----------
    def output_info(self):
        """Output-stream identity + queue/backlog evidence for the
        AV-sync investigation. None on non-mixer backends."""
        mixer = getattr(self.backend, "mixer", None)
        if mixer is None:
            return None
        snap = mixer.snapshot()
        return {"output": snap.get("output"),
                "sink_queue_cap_ms": self.sink_queue_cap_ms,
                "stats": {k: v for k, v in snap.get(
                    "stats", {}).items()
                    if k in ("pipe_queue_ms", "pipe_queue_max_ms",
                             "pipe_full_writes", "alsa_delay_ms",
                             "alsa_delay_max_ms", "silence_skips",
                             "writes", "bytes", "late_writes",
                             "write_gap_max_ms")}}

    def reopen_audio_output(self):
        """P1B isolation lever — rebuild the aplay stream while the
        player/mixer process stays up. Idle-only (mixer enforces)."""
        mixer = getattr(self.backend, "mixer", None)
        if mixer is None:
            return {"reopened": False,
                    "reason": "no mixer backend (simulated)"}
        return mixer.reopen_output()

    def set_sink_queue_cap(self, ms):
        """Live toggle of the bounded-queue regulator — diagnostic, not
        persisted; restart restores config default (off)."""
        try:
            ms = max(0.0, float(ms))
        except (TypeError, ValueError):
            return {"error": "cap must be numeric ms"}
        self.sink_queue_cap_ms = ms
        mixer = getattr(self.backend, "mixer", None)
        if mixer is not None:
            mixer.sink_queue_cap_ms = ms
        return {"sink_queue_cap_ms": ms}

    def reset_exec_window(self):
        """Recorder hook — zero per-execution maxima in the mixer."""
        mixer = getattr(self.backend, "mixer", None)
        if mixer is not None:
            mixer.reset_window_stats()

    def snapshot(self):
        # Single-owner truth: with the mixer the PCM handle lives in
        # the aplay CHILD — count holders cross-process. Expected 1;
        # 0 while cues are 'playing' means the output stream died.
        holders = (self.backend.pcm_holders()
                   if hasattr(self.backend, "pcm_holders")
                   else self._pcm_playback_fds())
        snap = {
            "backend": self.backend.name,
            "simulated": self.simulated,
            # Why auto fell back to simulation — None when the real
            # backend is running; the honesty signal for readiness.
            "fallback_reason": getattr(
                self.backend, "fallback_reason", None),
            "available": self.backend.available(),
            "aout": getattr(self.backend, "_aout", "auto"),
            "pcm_fds": None if holders is None else len(holders),
            "output_devices": self.backend.output_devices(),
            "master": dict(self.master),
            "ceiling": self.ceiling,
            "buses": {b: dict(v) for b, v in self.buses.items()},
            "solo_active": self._solo_active(),
            # Media-link diagnostics (v0.6.2) — verifies the Studio→player
            # path: bus-level effective %, what was last pushed to the
            # content player, and whether the link exists at all.
            "media_link": {
                "bus": C.AUDIO_BUS_MEDIA,
                "effective_pct": self._media_effective(),
                "pushed_pct": self._media_pushed,
                "linked": bool(self._media_cb),
            },
            "duck_pct": dict(self._bus_duck_pct),
            "duck_holds": dict(self._duck_holds),
            "persisted": bool(self._persist_cb),
            "duck_policy": dict(self.duck_policy),
            "instances": [
                {"id": i.id, "bus": i.bus, "asset_id": i.asset_id,
                 "label": i.label, "loop": i.loop, "gain": i.gain,
                 "state": i.state, "dialogue": i.dialogue,
                 "suppress_detection": i.suppress_detection,
                 "exec_id": i.exec_id, "elapsed_s": round(
                     self.now() - i.started_at, 1)}
                for i in self._instances.values()],
            "groups": {k: len(v) for k, v in self._groups.items()},
        }
        mix = getattr(self.backend, "mixer_snapshot", None)
        if mix:
            try:
                snap["mixer"] = mix()
            except Exception:
                snap["mixer"] = {"error": "snapshot failed"}
        return snap

    def is_done(self, inst_id):
        inst = self._instances.get(inst_id)
        if inst is None:
            return True
        if inst.state in ("completed", "stopped", "failed"):
            return True
        return self.backend.is_done(inst)

    def safe_state(self):
        """Silence everything — estop/abort/shutdown path."""
        self._bus_duck_pct.clear()
        self._duck_holds.clear()
        self.stop_all()
        self._emit("audio_stopped", "safe state — all audio stopped")
        self._flush_events()

    def shutdown(self):
        self._stop.set()
        self.safe_state()
        self.backend.shutdown()


def _probe_endpoint(spec, timeout_s=6.0):
    """Bounded, SILENT endpoint-availability check — opens the ALSA
    pcm via aplay with ~1s of raw silence so a bad spec (syntax,
    missing card, busy) is reported at RESOLUTION time with an
    actionable error instead of silently degrading every play.
    Returns (ok, note)."""
    import shutil
    import subprocess
    import re
    if not spec or shutil.which("aplay") is None:
        return True, "skipped"
    m = re.search(r"RATE=(\d+)", spec)
    rate = m.group(1) if m else "48000"
    try:
        r = subprocess.run(
            ["aplay", "-D", spec, "-t", "raw", "-f", "S16_LE",
             "-r", rate, "-c", "2", "-d", "1", "/dev/zero"],
            stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout_s)
        if r.returncode == 0:
            return True, "opened"
        err = (r.stderr or r.stdout or b"").decode(
            "utf8", "replace").strip()
        return False, (err.splitlines() or ["aplay failed"])[-1]
    except subprocess.TimeoutExpired:
        return False, "probe timed out"
    except OSError as e:
        return False, f"probe unavailable: {e}"


def resolve_output_device(acfg):
    """Resolve the commissioned output spec ONCE — the unified mixer
    is the single owner of that stream for the process lifetime; the
    media pipeline produces NO audio of its own (predecoded PCM flows
    through the same mixer — defect #005's device disagreement is
    impossible by construction).

    The multi-client ``dmix:`` promotion (``output_share``/
    ``output_rate``) is retired: every shared-endpoint route was
    proven silent on the commissioned hardware. A leftover config
    logs a deprecation warning and is ignored — no destructive
    migration.

    Returns {"spec", "resolved", "info"}; `resolved` is the stable
    ALSA id to hand the mixer's aplay child (or None → system
    default); `info["device"]` keeps the raw hardware id.
    """
    spec = acfg.get("output_device")
    if not spec:
        return {"spec": None, "resolved": None,
                "info": {"reason": "uncommissioned"}}
    if acfg.get("output_share") is not None or \
            acfg.get("output_rate") is not None:
        log.warning("audio: output_share/output_rate are retired "
                    "(single-owner mixer) — ignoring; remove them "
                    "from config.yaml")
    from .hw_ids import wait_for_device
    wait_s = float(acfg.get("device_wait_s", 10.0))
    rid, info = wait_for_device(spec, kind="playback",
                                timeout_s=wait_s)
    if rid:
        usb = info.get("usb") or {}
        ident = ""
        if usb:
            ident = (" [usb %s:%s%s%s]"
                     % (usb.get("vid"), usb.get("pid"),
                        (" sn:" + str(usb["serial"]))
                        if usb.get("serial") else "",
                        (" @" + str(usb["devpath"]))
                        if usb.get("devpath") else ""))
        if rid != spec or ident:
            log.info("audio: output %r%s → %r (%s)",
                     spec, ident, rid, info.get("reason"))
        info["device"] = rid
        # Bounded silent probe on the EXACT endpoint the mixer will
        # own — a bad spec is reported at resolution time, not as
        # silence at first play.
        ok, note = _probe_endpoint(rid)
        info["endpoint_probe"] = note
        if not ok:
            log.warning("audio: output %r probe failed (%s)",
                        rid, note)
        return {"spec": spec, "resolved": rid, "info": info}
    # Absent commissioned hardware: resolved=None + the spec's
    # re-resolver reaches the mixer, which waits with bounded backoff
    # instead of substituting 'default' (the cold-boot defect: 70
    # reopens against the wrong device).
    log.warning("audio: commissioned output %r absent (%s) — mixer "
                "will keep retrying; 'default' is NOT substituted",
                spec, info.get("reason"))
    return {"spec": spec, "resolved": None, "info": info}


def create_audio_engine(config, events, now=None, auto_thread=True,
                        media_volume_cb=None, persist_cb=None,
                        output_factory=None):
    """Factory honoring config['audio'] — backend: auto|mixer|simulated.

    'vlc'/'libvlc' are retired names — the concurrent-libVLC backend
    was proven silent on the commissioned hardware and no longer
    exists; they map to 'auto' with a deprecation warning.

    Honest fallback contract (no simulated audio masquerading as
    production):
      auto   → MixerAudioBackend when its mandatory deps and the
               output stream are available; otherwise SimAudioBackend
               marked with `fallback_reason` — the health provider
               reports DEGRADED (simulated), never HEALTHY.
      mixer  → hard requirement: raises AudioError listing the missing
               deps — the runtime records audio_output FAILED.
      simulated → explicit dev/test mode only.
    """
    acfg = dict((config or {}).get("audio") or {})
    kind = acfg.get("backend", "auto")
    if kind in ("vlc", "libvlc"):
        log.warning("audio: backend '%s' is retired — the concurrent "
                    "libVLC output is silent on commissioned hardware; "
                    "using 'auto' (unified mixer)", kind)
        kind = "auto"
    backend = None
    fallback_reason = None
    # main.py resolves once and shares the result via
    # 'output_resolution'/'resolved_output_device' so the mixer and the
    # media players cannot disagree. Standalone callers still resolve
    # here.
    output_resolution = acfg.get("output_resolution")
    resolved = acfg.get("resolved_output_device")
    if kind in ("auto", "mixer") and output_resolution is None:
        # Resolve the commissioned output to a stable, present ALSA id.
        # Numeric hw:N specs resolve through the card name; a missing
        # USB speaker waits briefly for enumeration then falls back to
        # 'default' so silence is graceful, not a crash.
        output_resolution = resolve_output_device(acfg)
        resolved = output_resolution["resolved"]
    if kind in ("auto", "mixer"):
        # Commissioned specs get a re-resolver so the mixer's reopen
        # supervisor tracks enumeration changes (usb: VID:PID specs
        # survive ALSA card-name renumbering; CARD= specs re-resolve
        # when the card returns). resolved=None + commissioned → the
        # mixer waits for the hardware — 'default' is NEVER
        # substituted for absent commissioned hardware.
        device_resolver = None
        _spec = (output_resolution or {}).get("spec")
        if _spec:
            from .hw_ids import resolve_playback

            def device_resolver():
                return resolve_playback(_spec)
        try:
            backend = MixerAudioBackend(
                resolved, output_factory=output_factory,
                device_resolver=device_resolver,
                commissioned=bool(_spec))
            backend.output_resolution = output_resolution
        except Exception as e:
            if kind == "mixer":
                raise AudioError(
                    f"mixer backend requested but unavailable: {e}")
            # auto → simulated, but explicitly: the reason is recorded
            # on the backend and surfaced through snapshot + health
            # (DEGRADED/simulated) — never masqueraded as real audio.
            fallback_reason = str(e)
            log.warning("audio: unified mixer unavailable (%s) — "
                        "simulated backend (degraded)", e)
    if backend is None:
        backend = SimAudioBackend(now=now,
                                  available=acfg.get("available", True))
        backend.output_resolution = output_resolution
        backend.fallback_reason = fallback_reason
    engine = AudioEngine(backend, now=now, config=acfg,
                         media_volume_cb=media_volume_cb,
                         persist_cb=persist_cb,
                         auto_thread=auto_thread)

    def _emit(etype, message, data=None):
        if events is not None:
            try:
                events.log(etype, message, data=data, source="audio")
            except TypeError:
                events.log(etype, message, data=data)
        if acfg.get("on_event"):
            acfg["on_event"](etype, message, data)

    engine.on_event = _emit
    return engine
