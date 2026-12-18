"""Simulated Magic Mirror Runtime.

Implements the same method surface as RuntimeClient so Studio works end-to-end
with no Raspberry Pi. State transitions, diagnostics and event logs are
simulated — Studio always labels this data as simulated in the UI.
"""

import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from shared import constants as C
from shared.schemas import ok, err, new_correlation_id
from runtime.event_manager import EventManager
from runtime.experience_director import (
    DirectorError, ExperienceDirector, SimulatedSubsystem)


class _SimEventSink:
    """EventManager-shaped shim feeding SimulatedRuntime._log — which
    also mirrors into the sim's real EventManager bus so the run-report
    recorder sees seq/t_mono-stamped entries exactly like hardware."""
    def __init__(self, sim):
        self.sim = sim

    def log(self, etype, message, severity="info", source="director",
            device_id=None, correlation_id=None, data=None):
        self.sim._log(etype, message, severity=severity, data=data,
                      source=source, device_id=device_id,
                      correlation_id=correlation_id)


class _SimMedia(SimulatedSubsystem):
    """Media cues drive the sim runtime's own playback state."""
    def __init__(self, sim):
        super().__init__("media")
        self.sim = sim

    def execute(self, cue, ctx):
        t, p = cue.get("type", ""), cue.get("params") or {}
        if t == "media.black":
            self.sim.black(); return True, "black"
        if t == "media.stop":
            self.sim.stop(); return True, "stopped"
        if t == "media.animation_state":
            r = self.sim.animation_state(p.get("state"))
            return r.get("ok", False), str(r.get("error") or "ok")
        if t in ("media.play", "media.play_loop"):
            r = self.sim.play(asset_id=p.get("asset_id"),
                              path=p.get("path"),
                              loop=t.endswith("loop") or p.get("loop"),
                              exec_id=(ctx or {}).get("_exec_id"))
            return r.get("ok", False), str(r.get("error") or "playing")
        if t == "media.play_category":
            r = self.sim.play_category(
                p.get("category"), character_id=p.get("character_id"),
                asset_id=p.get("asset_id"), loop=p.get("loop"),
                selection=p.get("selection"))
            return r.get("ok", False), str(r.get("error") or "ok")
        return False, f"unknown media cue {t}"


class _SimAssets:
    """AssetManager-shaped shim — sim assets have no real files; paths
    are sim:// URIs the SimAudioBackend records verbatim."""
    def __init__(self, sim):
        self.sim = sim

    def get(self, asset_id):
        return self.sim._assets.get(asset_id)

    def path_for(self, asset_id):
        return f"sim://{asset_id}" if asset_id in self.sim._assets \
            else None

    def list(self):
        return list(self.sim._assets.values())


class _SimAudioCtx:
    """Minimal ctx namespace for runtime.subsystems.AudioSubsystem."""
    def __init__(self, sim):
        self.assets = _SimAssets(sim)
        self.audio = sim.audio
        self.audio_presets = {}


class _SimAudio(SimulatedSubsystem):
    """Audio cues -> the sim's real AudioEngine (SimAudioBackend).
    execute mirrors runtime AudioSubsystem; is_done pumps the engine so
    completions/ducking advance with sim time."""
    def __init__(self, sim):
        super().__init__("audio")
        self.sim = sim
        self._inst_by_cue = {}

    def execute(self, cue, ctx):
        p = cue.get("params") or {}
        eng = self.sim.audio
        t = cue.get("type", "")
        try:
            if t in ("audio.play", "audio.loop", "audio.play_group"):
                path = p.get("path") or \
                    self.sim._audio_ctx.assets.path_for(
                        p.get("asset_id") or "") or \
                    f"sim://{p.get('asset_id') or p.get('clip') or 'x'}"
                inst = eng.play(
                    source=path,
                    bus=p.get("bus") or (
                        "ambience" if t == "audio.loop"
                        else "sound_effects"),
                    asset_id=p.get("asset_id") or p.get("clip"),
                    loop=t == "audio.loop" or bool(p.get("loop")),
                    gain=p.get("gain", p.get("volume", 100)),
                    duration_s=p.get("duration_s")
                        or (p.get("sim_duration_ms") or 0) / 1000.0
                        or None,
                    dialogue=bool(p.get("dialogue")),
                    exec_id=(ctx or {}).get("_exec_id"), owner=cue["id"])
                self._inst_by_cue[cue["id"]] = inst.id
                return True, f"playing {inst.label} on {inst.bus}"
            if t in ("audio.stop", "audio.stop_all"):
                n = eng.stop(bus=p.get("bus"),
                             exec_id=(ctx or {}).get("_exec_id"),
                             fade_out_ms=p.get("fade_out_ms", 0))
                return True, f"stopped {n}"
            if t == "audio.pause":
                eng.pause(bus=p.get("bus")); return True, "paused"
            if t == "audio.resume":
                eng.resume(bus=p.get("bus")); return True, "resumed"
            if t == "audio.fade":
                eng.fade(inst_id=p.get("instance"), bus=p.get("bus"),
                         to_pct=p.get("to", 0),
                         duration_ms=p.get("duration_ms", 500),
                         stop_at_end=bool(p.get("stop_at_end")))
                return True, "fading"
            if t in ("audio.volume", "audio.set_volume"):
                eng.set_volume(p.get("bus", "master"),
                               p.get("level", p.get("volume", 60)))
                return True, "volume set"
            if t == "audio.set_mute":
                eng.set_mute(p.get("bus", "master"),
                             bool(p.get("muted", True)))
                return True, "mute set"
            if t == "audio.apply_preset":
                return True, "preset applied (sim)"
        except Exception as e:
            return False, f"audio error: {e}"
        return False, f"unknown audio cue {t}"

    def cancel(self, cue):
        iid = self._inst_by_cue.pop(cue.get("id"), None)
        if iid:
            self.sim.audio.stop(inst_id=iid)

    def is_done(self, cue):
        self.sim.audio.pump()           # drive completions/ramps
        iid = self._inst_by_cue.get(cue.get("id"))
        return None if iid is None else self.sim.audio.is_done(iid) \
            or None

    def safe_state(self):
        self.sim.audio.safe_state()
        self._inst_by_cue.clear()


class _SimFx(SimulatedSubsystem):
    """Lighting/physical cues drive the sim runtime's esp32 zones."""
    def __init__(self, sim, kind):
        super().__init__(kind)
        self.sim, self.kind = sim, kind

    def execute(self, cue, ctx):
        t, p = cue.get("type", ""), cue.get("params") or {}
        mapping = {"lighting.effect": "set_scene",
                   "lighting.zone": "set_scene",
                   "lighting.transition": "set_scene",
                   "lighting.set": "set_brightness",
                   "lighting.fade": "set_brightness",
                   "lighting.off": "lighting_dormant",
                   "physical.effect": "start_effect",
                   "physical.stop": "stop_effect",
                   "physical.reset": "stop_effect"}
        cmd = mapping.get(t)
        if not cmd:
            return False, f"unknown {self.kind} cue {t}"
        r = self.sim.esp32_command(cmd, zone=p.get("zone"), params=p)
        return r.get("ok", False), str(r.get("error") or "ok")


class _SimHost:
    """DiagnosticProvider-shaped host provider — simulated metrics,
    explicitly flagged."""
    subsystem_type = "runtime_host"
    data_source = "simulated"

    def __init__(self, sim):
        self.sim = sim
        self.subsystem_id = "runtime_host"
        self.display_name = "Raspberry Pi Runtime"
        self.device_id = getattr(sim.device, "id", "sim-device")
        self.simulated = True

    def collect(self):
        from shared import diagnostics_contract as DC
        return {
            "info": {"uptime_s": round(
                time.time() - self.sim.started_at, 1),
                "software_version": C.VERSION},
            "health": (DC.HEALTH_MAINTENANCE if self.sim._maintenance
                       else DC.HEALTH_HEALTHY),
            "integration_status": DC.INTEGRATION_COMMISSIONED,
            "metrics": {
                "cpu_percent": DC.metric(4.2, "%"),
                "memory_percent": DC.metric(31.5, "%"),
                "uptime_s": DC.metric(
                    round(time.time() - self.sim.started_at, 1), "s"),
            },
            "fault_candidates": [], "managed_fault_codes": [],
            "detail": {"platform": "simulated", "state": self.sim.state},
            "capabilities": ["host_metrics"],
        }


class SimulatedRuntime:
    """In-memory fake runtime bound to a Device row (mode='simulated')."""

    def __init__(self, device=None):
        self.device = device
        self.state = C.STATE_DORMANT
        self.character_id = getattr(device, "active_character_id", None)
        self._volume = 60
        self.started_at = time.time()
        self.current_asset = None
        self._events = []
        # unified event bus — every _log entry lands here (seq + t_mono
        # stamped) so the ExecutionRecorder assembles rehearsal reports
        # identical in shape to hardware records.
        self._events_bus = EventManager(capacity=1000)
        self._assets = {}  # asset_id -> meta
        self._experiences = {}
        self._profiles = {}
        self._display_cfg = dict(C.DISPLAY_DEFAULTS)
        self._esp32_zones = {
            z: {"scene": "off", "brightness": 0, "effect": None}
            for z in C.ESP32_ZONES}
        self._maintenance = False
        self._last_cat_asset = {}  # category -> last played asset_id
        self._playback = {
            "asset_id": None, "asset_name": None, "category": None,
            "status": None, "position_ms": None, "duration_ms": None,
            "percent_complete": None, "loop": False, "on_complete": None,
            "started_at": None,
            "last_error": None, "backend": "simulated", "hw_accel": None,
        }
        self._log("runtime_startup", "Simulated runtime initialized")
        # Experience Director — the real orchestrator on simulated
        # subsystems, so Studio rehearsals against a sim device execute
        # genuinely rather than pretending.
        self._director_events = EventManager(capacity=400)
        # AudioEngine on a simulated backend — real bus/ducking/pump
        # logic, clearly labeled simulated, never touches hardware.
        from runtime.audio_engine import (
            AudioEngine, SimAudioBackend)
        self.audio = AudioEngine(
            SimAudioBackend(),
            on_event=self._on_audio_event,
            media_volume_cb=lambda pct: self.set_volume(pct),
            auto_thread=False)
        self._audio_ctx = _SimAudioCtx(self)
        # Guest Interaction Engine — the REAL engine + state machine on
        # the SimulatedMicProvider: rehearsal and lab exercises execute
        # the shipped logic, labelled simulated via the provider flag.
        from runtime.interaction import InteractionEngine
        self.interaction = InteractionEngine(
            cfg={"provider": "simulated"},
            events_log=_SimEventSink(self),
            on_director_event=lambda e: self.director.handle_event(e),
            playback_active=lambda: self._sim_playback_active())
        # Speech Recognition Engine — real engine + rules on the
        # SimulatedSpeechProvider: the lab's phrase-test and scripted
        # transcripts execute shipped matching/activation logic.
        from runtime.speech import (SimulatedSpeechProvider,
                                    SpeechEngine)
        self.speech = SpeechEngine(
            cfg={"provider": "simulated", "mode": "monitor"},
            provider=SimulatedSpeechProvider(
                {"provider": "simulated"}),
            events_log=_SimEventSink(self),
            on_director_event=lambda e: self.director.handle_event(e),
            playback_active=lambda: self._sim_playback_active(),
            experience_active=lambda: bool(
                getattr(self, "director", None)
                and self.director._exec is not None),
            runtime_state=lambda: self.state,
            request_activation=self._sim_speech_activation)
        from runtime.subsystems import InteractionSubsystem
        self._sim_subs = {
            "media": _SimMedia(self),
            "lighting": _SimFx(self, "lighting"),
            "physical": _SimFx(self, "physical"),
            "audio": _SimAudio(self),
            "voice": SimulatedSubsystem("voice"),
            "interaction": InteractionSubsystem(
                SimpleNamespace(interaction=self.interaction,
                                speech=self.speech)),
        }
        self.director = ExperienceDirector(
            self._sim_subs, _SimEventSink(self),
            device_id=getattr(device, "id", "sim-device"))
        # Execution Run Reports — same recorder as the live runtime;
        # records carry simulated:true + type 'rehearsal' so they can
        # never be mistaken for hardware evidence.
        from runtime.reporting import (ExecutionRecorder,
                                       REPORTING_DEFAULTS, build_info)
        _bi = build_info()
        self.report_recorder = ExecutionRecorder(
            store=None,
            config=dict(REPORTING_DEFAULTS, flush_interval_s=0.5),
            events=self._events_bus,
            providers={
                "device_id":
                    lambda: getattr(self.device, "id", "sim-device"),
                "character_id": lambda: self.character_id,
                "uptime": lambda: round(time.time() - self.started_at, 1),
                "simulated": lambda: True,
                "exec_kind": lambda: "rehearsal",
                "studio_build": lambda: {
                    "name": "magic-mirror-studio",
                    "version": _bi.get("version"),
                    "git_commit": _bi.get("git_commit"),
                    "git_dirty": _bi.get("git_dirty")},
                "config": lambda: {
                    "effective": {"simulated": True,
                                  "interaction": dict(
                                      self.interaction._cfg),
                                  "speech": dict(self.speech._cfg)},
                    "sources": {"yaml": None, "env": [],
                                "persisted": {}, "defaults": "sim"},
                    "overrides": []},
                "environment": lambda: {
                    "host": {"platform": "simulated", "simulated": True},
                    "components": {"media_backend": "simulated",
                                   "audio_backend": "simulated",
                                   "interaction_provider":
                                       self.interaction.provider.name,
                                   "speech_provider":
                                       self.speech.provider.name},
                    "simulated": True},
                "final_state": self._sim_final_state,
                "av": lambda: None,
                "audio": lambda: self.audio.snapshot(),
                "definition": lambda eid:
                    (self.director._defs or {}).get(eid),
                "assets": lambda dfn: [
                    {"asset_id": a.get("asset_id"),
                     "available": True,
                     "filename": a.get("filename"),
                     "name": a.get("name"),
                     "type": a.get("media_type"),
                     "duration_s": (a.get("duration_ms") or 0) / 1000.0,
                     "resolution": None, "category": a.get("category")}
                    for s in (dfn or {}).get("scenes", [])
                    for c in s.get("cues", [])
                    for a in [self._assets.get(
                        (c.get("params") or {}).get("asset_id")) or {}]
                    if a],
            })
        # SHDE — real engine + real ESP32 provider over a simulated
        # client; collected lazily at read time (no background thread).
        from runtime.health.engine import HealthEngine
        from runtime.health.store import HealthStore
        from runtime.health.providers.esp32 import (Esp32Provider,
                                                    SimEsp32Client)
        self._esp32_client = SimEsp32Client()
        self.health_engine = HealthEngine(
            store=HealthStore(":memory:"), auto_thread=False,
            events_log=_SimEventSink(self),
            config={"interval_s": 2, "stale_after_s": 10,
                    "confirm_collections": 2})
        self.health_engine.register(Esp32Provider(
            self._esp32_client, device_id="sim-esp32"))
        self.health_engine.register(_SimHost(self))
        from runtime.health.providers.interaction import \
            InteractionHealthProvider
        self.health_engine.register(InteractionHealthProvider(
            SimpleNamespace(
                config=SimpleNamespace(device_id="sim-device"),
                interaction=self.interaction)))
        from runtime.health.providers.speech import SpeechHealthProvider
        self.health_engine.register(SpeechHealthProvider(
            SimpleNamespace(
                config=SimpleNamespace(device_id="sim-device"),
                speech=self.speech)))
        self._last_health_collect = 0.0
        self.health_engine.collect_now()

    # -- helpers -----------------------------------------------------------

    def _sim_playback_active(self):
        return self._playback.get("status") in (
            "starting", "active", "paused") or bool(self.audio._instances)

    def _sim_final_state(self):
        """Final-state reconciliation for rehearsal reports — same shape
        as runtime.reporting.final_state, honestly labeled simulated."""
        fs = {"runtime_state": self.state,
              "maintenance": self._maintenance,
              "director": None, "media": dict(self._playback),
              "audio": None, "interaction": None, "speech": None,
              "esp32": {"zones": self._esp32_zones},
              "simulated": True, "findings": []}
        try:
            fs["director"] = self.director.snapshot()
        except Exception:
            pass
        try:
            fs["audio"] = self.audio.snapshot()
        except Exception:
            pass
        try:
            fs["interaction"] = self.interaction.status()
        except Exception:
            pass
        try:
            fs["speech"] = self.speech.status()
        except Exception:
            pass
        try:
            if self.audio._instances:
                fs["findings"].append(
                    f"{len(self.audio._instances)} audio instance(s) "
                    "still active")
        except Exception:
            pass
        if (fs["interaction"] or {}).get("state") in (
                "armed", "listening", "speech_active",
                "end_of_speech_candidate"):
            fs["findings"].append("interaction session still active")
        if (fs["speech"] or {}).get("mode") == "interaction":
            fs["findings"].append(
                "speech recognition still in interaction mode — "
                "global activation not restored")
        if self._playback.get("status") in ("starting", "active",
                                            "paused"):
            fs["findings"].append(
                f"media playback still active "
                f"({self._playback['status']})")
        return fs

    # -- run reports --------------------------------------------------------

    def reports(self, filters=None):
        return ok({"reports": self.report_recorder.list(filters or {}),
                   "simulated": True})

    def report(self, exec_id):
        rep = self.report_recorder.get(exec_id)
        if rep is None:
            return err("not_found", f"report {exec_id} not found")
        return ok({"report": rep, "simulated": True})

    def report_annotate(self, exec_id, obs):
        rep = self.report_recorder.annotate(exec_id, obs or {})
        if rep is None:
            return err("not_found", f"report {exec_id} not found")
        return ok({"report_id": exec_id,
                   "observations": rep.get("observations"),
                   "simulated": True})

    def report_delete(self, exec_id):
        return ok({"deleted": bool(
            self.report_recorder.delete(exec_id)),
            "simulated": True})

    # -- interaction (real engine, simulated provider) ------------------------

    def interaction_status(self):
        return ok({"interaction": self.interaction.status(),
                   "simulated": True})

    def interaction_devices(self):
        return ok({"devices": self.interaction.provider.devices(),
                   "provider": self.interaction.provider.name,
                   "simulated": True})

    def interaction_config(self, cfg=None):
        if cfg is None:
            return ok({"config": dict(self.interaction._cfg),
                       "simulated": True})
        res = self.interaction.update_config(cfg)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def interaction_arm(self, params=None):
        return ok({**self.interaction.arm(params or {}),
                   "simulated": True})

    def interaction_cancel(self):
        return ok({**self.interaction.cancel("studio"),
                   "simulated": True})

    def interaction_calibrate(self, seconds=2.0):
        # engine-orchestrated (not provider-level) — the accepted floor
        # applies + persists through update_config, and the Lab sees
        # the same interaction.calibration_* event stream as Runtime
        return ok({**self.interaction.calibrate(
            {"seconds": float(seconds)}), "simulated": True})

    def interaction_simulate(self, action=None, **kw):
        prov = self.interaction.provider
        fns = {"speech": lambda: prov.simulate_speech(
                   ms=int(kw.get("ms", 800)),
                   level_dbfs=float(kw.get("level_dbfs", -30.0))),
               "silence": lambda: prov.simulate_silence(
                   ms=int(kw.get("ms", 2000))),
               "response": lambda: prov.simulate_response(
                   speech_ms=int(kw.get("speech_ms", 800)),
                   trail_ms=int(kw.get("trail_ms", 1800))),
               "timeout": prov.simulate_timeout,
               "failure": lambda: prov.inject_failure(
                   kw.get("error", "simulated device failure"))}
        fn = fns.get(action)
        if not fn:
            return err("validation_error",
                       f"action must be one of {sorted(fns)}")
        return ok({"simulated": True, **fn()})

    # -- speech (real engine, simulated provider) ------------------------------

    def _sim_speech_activation(self, experience_id, context=None):
        try:
            res = self.director.start(
                experience_id,
                scene_id=(context or {}).get("scene_id"))
            return {"outcome": "activated", **(res or {})}
        except DirectorError as e:
            return {"outcome": "rejected", "reason": e.code,
                    "message": str(e)}

    def speech_status(self):
        return ok({"speech": self.speech.status(), "simulated": True})

    def speech_config(self, cfg=None):
        if cfg is None:
            return ok({"config": dict(self.speech._cfg),
                       "simulated": True})
        res = self.speech.update_config(cfg)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def speech_models(self):
        return ok({"models": [], "active_model": None,
                   "provider": self.speech.provider.name,
                   "simulated": True})

    def speech_mode(self, mode):
        res = self.speech.set_mode(mode)
        if res.get("error"):
            return err("validation_error", res["error"])
        return ok({**res, "simulated": True})

    def speech_rules(self):
        return ok({"rules": self.speech.rules(), "simulated": True})

    def speech_set_rules(self, rules):
        res = self.speech.set_rules(rules)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def speech_upsert_rule(self, rule):
        res = self.speech.upsert_rule(rule)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def speech_delete_rule(self, rule_id):
        res = self.speech.delete_rule(rule_id)
        if not res.get("deleted"):
            return err("not_found", f"rule '{rule_id}' not found")
        return ok({**res, "simulated": True})

    def speech_groups(self):
        return ok({"groups": self.speech.group_status(),
                   "simulated": True})

    def speech_groups_reset(self, group_id=None):
        return ok({**self.speech.reset_group_history(group_id),
                   "simulated": True})

    def speech_sequences(self):
        return ok({"sequences": self.speech.sequences(),
                   "simulated": True})

    def speech_set_sequences(self, sequences):
        res = self.speech.set_sequences(sequences)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def speech_upsert_sequence(self, sequence):
        res = self.speech.upsert_sequence(sequence)
        if res.get("errors"):
            return err("validation_error", "; ".join(res["errors"]))
        return ok({**res, "simulated": True})

    def speech_delete_sequence(self, sid):
        res = self.speech.delete_sequence(sid)
        if not res.get("deleted"):
            if res.get("reason") == "referenced":
                return err("referenced",
                           f"sequence '{sid}' is referenced by voice "
                           f"rules {res.get('rules')}")
            return err("not_found", f"sequence '{sid}' not found")
        return ok({**res, "simulated": True})

    def speech_sequence_reset(self, sid):
        res = self.speech.reset_group_history(sid)
        if not res.get("reset") and res.get("reason") == "run_active":
            return err("run_active",
                       "a sequence experience is in flight — abort it "
                       "before resetting progression")
        return ok({**res, "simulated": True})

    def speech_test(self, text):
        return ok({**self.speech.test_match(text), "simulated": True})

    def speech_control(self, action):
        if action == "clear_transcript":
            return ok({**self.speech.clear_transcripts(),
                       "simulated": True})
        if action == "clear_journal":
            return ok({**self.speech.clear_journal(),
                       "simulated": True})
        if action == "reset":
            self.speech.provider.reset()
            return ok({"reset": True, "simulated": True})
        return err("validation_error",
                   "action must be clear_transcript|clear_journal|reset")

    def speech_simulate(self, action=None, **kw):
        prov = self.speech.provider
        if action == "partial":
            prov.feed_partial(kw.get("text", ""))
            return ok({"simulated": True, "fed": "partial"})
        if action == "final":
            prov.feed_final(kw.get("text", ""),
                            confidence=kw.get("confidence"))
            return ok({"simulated": True, "fed": "final"})
        if action == "text":
            prov.feed_text(kw.get("text", ""),
                           confidence=kw.get("confidence", 0.9))
            return ok({"simulated": True, "fed": "text"})
        if action == "failure":
            return ok({"simulated": True,
                       **prov.inject_failure(
                           kw.get("error",
                                  "simulated recognition failure"))})
        return err("validation_error",
                   "action must be partial|final|text|failure")

    def speech_journal(self, limit=100):
        return ok({"events": self.speech.journal(limit),
                   "simulated": True})

    # -- operational resilience (v0.9) ------------------------------------------

    def system_readiness(self):
        return ok({
            "ready": True, "failed": [], "degraded": ["microphone"],
            "components": [
                {"component": c, "status": "ok",
                 "critical": True, "detail": ""}
                for c in ("state_machine", "media_engine",
                          "asset_store", "sequence_engine",
                          "animation_engine", "audio_engine",
                          "interaction_engine", "experience_director",
                          "http_api")] + [
                {"component": "esp32_coprocessor", "status": "ok",
                 "critical": False, "detail": "simulated"},
                {"component": "speech_engine", "status": "degraded",
                 "critical": False,
                 "detail": "provider=simulated"},
                {"component": "microphone", "status": "degraded",
                 "critical": False, "detail": "provider=simulated"},
                {"component": "health_engine", "status": "ok",
                 "critical": False, "detail": ""},
                {"component": "appliance_mode", "status": "ok",
                 "critical": False, "detail": "development"}],
            "appliance": {"mode": "development",
                          "updated_by": "simulated"},
            "simulated": True})

    def system_lifecycle(self):
        return ok({"lifecycle": {
                        "version": C.VERSION,
                        "uptime_s": round(time.time() -
                                          self.started_at, 1),
                        "restarts": 0,
                        "last_termination": {"reason": "first boot"},
                        "heartbeat_age_s": 0.0,
                        "history": []},
                   "appliance": {"mode": "development"},
                   "simulated": True})

    def network_status(self):
        return ok({"network": {
                        "available": True, "connected": True,
                        "state": "connected", "kind": "wifi",
                        "device": "wlan0", "ip": "192.168.0.42",
                        "ssid": "simulated", "signal_dbm": 74,
                        "offline_s": None, "drops": 0,
                        "transitions": 0, "history": [],
                        "simulated": True},
                   "simulated": True})

    def _health_refresh(self):
        """Collect at most every 2s — sim cadence, deterministic."""
        if time.time() - self._last_health_collect >= 2:
            self._last_health_collect = time.time()
            self.health_engine.collect_now()

    def health_system(self):
        self._health_refresh()
        return ok(dict(self.health_engine.overview(), simulated=True))

    def health_subsystems(self):
        self._health_refresh()
        return ok({"subsystems": [self.health_engine.record(s)
                                  for s in self.health_engine._providers],
                   "simulated": True})

    def health_subsystem(self, sub_id):
        self._health_refresh()
        rec = self.health_engine.record(sub_id)
        return ok({"subsystem": rec, "simulated": True}) \
            if rec else err("not_found", f"unknown subsystem {sub_id}")

    def health_events(self, limit=100, **kw):
        self._health_refresh()
        return ok({"events": self.health_engine.events(limit=limit, **kw),
                   "simulated": True})

    def health_faults(self, lifecycle=None):
        self._health_refresh()
        return ok({"faults": self.health_engine.faults(
            lifecycle=lifecycle.split(",") if lifecycle else None),
            "simulated": True})

    def health_metrics(self, sub_id, metric, since=None, limit=200):
        self._health_refresh()
        return ok({"subsystem_id": sub_id, "metric": metric,
                   "points": self.health_engine.metrics(
                       sub_id, metric, since, limit),
                   "simulated": True})

    def health_snapshot(self):
        self._health_refresh()
        return ok(dict(self.health_engine.snapshot(runtime_info={
            "runtime": "Magic Mirror Runtime",
            "version": C.VERSION,
            "device_id": getattr(self.device, "id", "sim-device"),
            "state": self.state}), simulated=True))

    # -- helpers -----------------------------------------------------------

    def _log(self, event_type, message, severity="info", data=None,
             source="simulated_runtime", device_id=None,
             correlation_id=None):
        self._events.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "severity": severity,
            "source": source,
            "device_id": device_id or getattr(self.device, "id", None),
            "event_type": event_type,
            "message": message,
            "correlation_id": correlation_id or new_correlation_id(),
            "data": data or {},
            "simulated": True,
        })
        self._events = self._events[-500:]
        try:
            self._events_bus.log(
                event_type, message, severity=severity, source=source,
                device_id=device_id or getattr(self.device, "id", None),
                correlation_id=correlation_id, data=data)
        except Exception:
            pass

    def _transition(self, target):
        if target not in C.RUNTIME_STATES:
            return err(C.ERR_INVALID_STATE, f"unknown state {target}")
        allowed = C.TRANSITIONS.get(self.state, [])
        if target not in allowed:
            return err(
                C.ERR_INVALID_STATE,
                f"cannot transition {self.state} -> {target}",
            )
        prev = self.state
        self.state = target
        self._log("state_transition", f"{prev} -> {target}")
        return ok({"state": self.state})

    # -- client-compatible API ---------------------------------------------

    def health(self):
        return ok({
            "status": "ok",
            "runtime": C.RUNTIME_NAME,
            "version": C.VERSION,
            "simulated": True,
            "device_id": getattr(self.device, "id", "sim-device"),
        })

    def status(self):
        return ok({
            "state": self.state,
            "active_character_id": self.character_id,
            "current_asset": self.current_asset,
            "volume": self._volume,
            "volume_effective": self._volume,
            "uptime_sec": round(time.time() - self.started_at, 1),
            "playback": dict(self._playback, simulated=True),
            "maintenance": self._maintenance,
            "esp32": {"connected": True, "transport": "simulated",
                      "zones": self._esp32_zones, "simulated": True},
            "audio": {"backend": "simulated", "simulated": True,
                      "instances": len(self.audio._instances)},
            "simulated": True,
        })

    def _on_audio_event(self, etype, message, data=None):
        self._log(etype, message,
                  data=dict(data or {}, simulated=True))
        if etype in ("audio_completed", "audio_failed", "audio_stopped"):
            self.director.handle_event(
                {"type": etype, "source": "audio", "data": data or {}})

    def diagnostics(self):
        return ok({
            "uptime_sec": round(time.time() - self.started_at, 1),
            "cpu_percent": 4.2,
            "memory_percent": 31.5,
            "cpu_temp_c": None,
            "storage_free_mb": 8192,
            "state": self.state,
            "simulated": True,
        })

    def capabilities(self):
        return ok({
            "playback": ["video", "audio", "image"],
            "volume_control": True,
            "experiences": True,
            "simulated_events": True,
            "restart": True,
            "media_categories": C.MEDIA_CATEGORIES,
            "category_trigger": True,
            "playback_options": {"loop": True, "end_black": True,
                                 "hold_frame": True},
            "simulated": True,
        })

    def events(self, limit=100):
        return ok({"events": self._events[-limit:], "simulated": True})

    def assets(self):
        return ok({"assets": list(self._assets.values()), "simulated": True})

    def upload_asset(self, file_path, meta, correlation_id=None):
        asset_id = meta.get("asset_id") or uuid.uuid4().hex
        self._assets[asset_id] = dict(meta, asset_id=asset_id,
                                      simulated=True)
        self._log("asset_transfer", f"simulated upload {asset_id}",
                  data={"asset_id": asset_id})
        return ok({"asset_id": asset_id, "checksum_verified": True})

    def update_asset_meta(self, asset_id, meta):
        if asset_id not in self._assets:
            return err(C.ERR_ASSET_MISSING, "asset not on device")
        self._assets[asset_id].update(meta or {})
        self._log("asset_transfer",
                  f"simulated meta update {asset_id}",
                  data={"asset_id": asset_id, "meta": meta})
        return ok({"asset_id": asset_id,
                   "meta": dict(self._assets[asset_id])})

    def play(self, asset_id=None, path=None, loop=False, media_type=None,
             category=None, exec_id=None):
        if self.state in (C.STATE_DORMANT,):
            self._transition(C.STATE_AWAKENING)
        self.current_asset = asset_id or path
        meta = self._assets.get(asset_id, {})
        dur = meta.get("duration_ms") or 1000
        self._playback.update({
            "asset_id": asset_id,
            "asset_name": meta.get("name") or asset_id,
            "category": category or meta.get("category"),
            "status": C.PB_ACTIVE, "position_ms": 0,
            "duration_ms": dur, "percent_complete": 0,
            "loop": bool(loop),
            "on_complete": "loop" if loop else "black",
            "started_at": time.time(),
            "last_error": None,
        })
        self._log("playback_started", f"simulated playback of {self.current_asset}",
                  data={"loop": loop, "exec_id": exec_id,
                        "internal": bool(exec_id)})
        return ok({"playing": self.current_asset, "state": self.state,
                   "playback": dict(self._playback)})

    def play_category(self, category, character_id=None, asset_id=None,
                      loop=False, selection=None):
        """Simulated Control Center trigger — same selection semantics as
        the runtime animation engine (no cross-character/category
        substitution, no immediate repeats)."""
        if character_id:
            self.character_id = character_id
        if self.state == C.STATE_MAINTENANCE:
            return err(C.ERR_MAINTENANCE, "in maintenance mode")
        if asset_id:
            pick = asset_id
            meta = self._assets.get(pick)
            if not meta:
                return err(C.ERR_ASSET_MISSING, "asset not on device")
        else:
            cands = [aid for aid, m in self._assets.items()
                     if m.get("category") == category
                     and m.get("enabled", True) not in (False, "false", "0", 0)
                     and (not m.get("character_id")
                          or m.get("character_id") == self.character_id)]
            if not cands:
                return err(C.ERR_ASSET_MISSING,
                           f"no deployed assets for '{category}'")
            last = self._last_cat_asset.get(category)
            pool = [c for c in cands if c != last] or cands
            if selection == "random":
                import random
                pick = random.choice(pool)
            else:  # auto — sequential with repeat avoidance
                idx = pool.index(last) + 1 if last in pool else 0
                pick = pool[idx % len(pool)]
            self._last_cat_asset[category] = pick
            meta = self._assets[pick]
        result = self.play(asset_id=pick, loop=loop, category=category)
        data = result.get("data", {})
        return ok({"triggered": True, "category": category,
                   "asset_id": pick,
                   "asset_name": meta.get("name") or pick,
                   "loop": bool(loop), **data})

    def stop(self):
        self.current_asset = None
        self._playback["status"] = C.PB_STOPPED
        self._log("playback_stopped", "simulated playback stopped")
        return ok({"stopped": True, "state": self.state})

    def black(self):
        self.current_asset = None
        self._playback["status"] = C.PB_STOPPED
        if self.state != C.STATE_DORMANT:
            # Force-return to dormant; black is always a legal recovery target.
            prev = self.state
            self.state = C.STATE_DORMANT
            self._log("state_transition", f"{prev} -> {C.STATE_DORMANT}")
        self._log("playback_stopped", "display returned to black")
        return ok({"state": self.state, "black": True})

    def set_volume(self, level):
        try:
            self._volume = max(0, min(100, int(level)))
        except (TypeError, ValueError):
            return err(C.ERR_VALIDATION, "volume must be 0-100")
        return ok({"volume": self._volume})

    def volume(self, level):
        return self.set_volume(level)

    def select_character(self, character_id):
        self.character_id = character_id
        self._log("character_selected", f"active character {character_id}")
        return ok({"active_character_id": character_id})

    def deploy_experience(self, experience):
        self._experiences[experience["id"]] = experience
        self._log("experience_executed", f"experience {experience['id']} deployed")
        return ok({"deployed": experience["id"]})

    def execute_experience(self, experience_id=None, experience=None):
        exp = experience or self._experiences.get(experience_id)
        if not exp:
            return err(C.ERR_NOT_FOUND, "experience not deployed")
        self._log("experience_executed", f"experience {exp['id']} executed",
                  data={"steps": len(exp.get("steps", []))})
        # Simulate running the steps synchronously in-memory.
        for step in exp.get("steps", []):
            action = step.get("action")
            params = step.get("params", {})
            if action in (C.ACTION_PLAY_VIDEO, C.ACTION_PLAY_AUDIO, C.ACTION_LOOP_MEDIA):
                self.current_asset = params.get("asset_id")
            elif action == C.ACTION_SET_VOLUME:
                self.set_volume(params.get("volume", self._volume))
            elif action == C.ACTION_SET_STATE:
                self._transition(params.get("state", self.state))
            elif action == C.ACTION_BLACK:
                self.black()
        return ok({"executed": exp["id"], "state": self.state})

    def stop_experience(self):
        self._log("playback_stopped", "experience execution stopped")
        return ok({"stopped": True})

    def simulate_event(self, event_name, params=None):
        self._log("simulated_event", f"simulated event: {event_name}",
                  data=params or {})
        normalized = {"presence": "presence_detected",
                      "motion": "motion_detected",
                      "wake": "presence_detected"}.get(
                          event_name, event_name)
        self.director.handle_event(
            {"type": normalized, "source": "simulated",
             "data": params or {}})
        if event_name == "presence" and self.state == C.STATE_DORMANT:
            self._transition(C.STATE_AWAKENING)
        return ok({"event": event_name, "state": self.state})

    # -- Experience Director surface ----------------------------------------

    def deploy_definition(self, definition):
        try:
            res = self.director.deploy(definition)
        except DirectorError as e:
            return err(e.code, str(e))
        self._experiences[definition["experience"]["id"]] = definition
        return ok(res)

    def director_status(self):
        return ok({"director": self.director.snapshot(),
                   "simulated": True})

    def director_start(self, experience_id=None, scene_id=None,
                       auto=False):
        try:
            return ok(self.director.start(experience_id,
                                          scene_id=scene_id, auto=auto))
        except DirectorError as e:
            return err(e.code, str(e))

    def director_abort(self):
        return ok(self.director.abort("studio abort") or
                  {"aborted": False})

    def director_depart(self):
        return ok(self.director.depart())

    def director_estop(self, reason="studio e-stop"):
        return ok(self.director.emergency_stop(reason) or {"estop": True})

    def director_event(self, evt):
        return ok(self.director.handle_event(evt))

    def director_log(self, limit=100, exec_id=None):
        evts = self._director_events.list(limit)
        if exec_id:
            evts = [e for e in evts
                    if (e.get("data") or {}).get("exec_id") == exec_id]
        return ok({"events": evts, "simulated": True})

    def restart(self):
        self.started_at = time.time()
        self.state = C.STATE_DORMANT
        self.audio.safe_state()
        self._log("runtime_startup", "simulated runtime restarted")
        return ok({"restarted": True})

    # -- audio (real engine, simulated backend) -------------------------------

    def audio_status(self):
        return ok({"audio": self.audio.snapshot(), "simulated": True})

    def audio_play(self, asset_id=None, path=None, bus=None, loop=False,
                   gain=100, duration_s=None, dialogue=False, **_):
        path = path or (f"sim://{asset_id}" if asset_id else None)
        try:
            inst = self.audio.play(
                source=path, bus=bus or "sound_effects",
                asset_id=asset_id, loop=loop, gain=gain,
                duration_s=duration_s, dialogue=dialogue, owner="api")
        except Exception as e:
            return err("audio_error", str(e))
        return ok({"instance": inst.id, "bus": inst.bus,
                   "simulated": True})

    def audio_stop(self, instance=None, bus=None, fade_out_ms=0, **_):
        self.audio.pump()
        return ok({"stopped": self.audio.stop(
            inst_id=instance, bus=bus, fade_out_ms=fade_out_ms),
            "simulated": True})

    def audio_stop_all(self):
        return ok({"stopped": self.audio.stop_all(), "simulated": True})

    def audio_volume(self, level, bus=None):
        try:
            self.audio.set_volume(bus or "master", level)
        except Exception as e:
            return err("audio_error", str(e))
        return ok({"bus": bus or "master", "level": level,
                   "simulated": True})

    def audio_mute(self, bus=None, muted=True):
        try:
            self.audio.set_mute(bus or "master", muted)
        except Exception as e:
            return err("audio_error", str(e))
        return ok({"bus": bus or "master", "muted": muted,
                   "simulated": True})

    def audio_solo(self, bus=None, soloed=True):
        try:
            self.audio.set_solo(bus, soloed)
        except Exception as e:
            return err("audio_error", str(e))
        return ok({"bus": bus, "soloed": soloed, "simulated": True})

    def audio_ducking(self, policy):
        self.audio.set_ducking(policy or {})
        return ok({"ducking": self.audio.duck_policy, "simulated": True})

    def audio_test(self, bus=None, asset_id=None, path=None,
                   duration_s=3, **_):
        return self.audio_play(asset_id=asset_id,
                               path=path or f"sim://test-{bus}",
                               bus=bus, duration_s=duration_s)

    def audio_output(self):
        """Simulated stream info — honest simulated values, never
        fabricated queue measurements."""
        info = self.audio.output_info() if hasattr(
            self.audio, "output_info") else None
        return ok({"output": info, "simulated": True})

    def audio_output_reopen(self):
        res = self.audio.reopen_audio_output() if hasattr(
            self.audio, "reopen_audio_output") else {
            "reopened": False, "reason": "simulated"}
        return ok({**res, "simulated": True})

    def audio_queue_cap(self, ms=None):
        if ms is None:
            return ok({"sink_queue_cap_ms":
                       self.audio.sink_queue_cap_ms,
                       "simulated": True})
        return ok({**self.audio.set_sink_queue_cap(ms),
                   "simulated": True})

    # -- Sprint 2 surface ----------------------------------------------------

    def display_status(self):
        return ok({
            "detected": {"session_type": "simulated", "connected": True,
                         "width": 600, "height": 1024, "refresh_hz": 60.0,
                         "orientation": "portrait", "source": "simulated"},
            "configured": dict(self._display_cfg),
            "size": {"w": 600, "h": 1024, "source": "simulated"},
            "surface_released": self._maintenance,
            "simulated": True,
        })

    def set_display_config(self, config):
        for k, v in (config or {}).items():
            if k in self._display_cfg:
                self._display_cfg[k] = v
        self._log("display_config_changed", "simulated display config",
                  data=config or {})
        return ok({"configured": dict(self._display_cfg),
                   "applied": {"applied_now": [], "pending": [],
                               "unsupported": []}, "simulated": True})

    def display_refresh(self):
        self._log("display_config_changed", "display refresh (simulated)")
        return ok({"refreshed": True,
                   "detection": {"width": 600, "height": 1024,
                                 "session_type": "simulated",
                                 "source": "simulated"},
                   "simulated": True})

    def display_test(self, seconds=None):
        self._log("display_config_changed", "display test (simulated)")
        return ok({"tested": True, "seconds": seconds or 8,
                   "pattern": "600x1024", "simulated": True})

    def screenshot(self):
        from runtime.display import black_png_bytes
        png = black_png_bytes(64, 64)
        return png, {"X-Capture-Method": "simulated",
                     "X-Capture-Timestamp": str(time.time()),
                     "X-Capture-Warning": "simulated capture"}

    def maintenance(self):
        self._maintenance = True
        self.state = C.STATE_MAINTENANCE
        self._log("maintenance_mode", "maintenance mode ON (simulated)")
        return ok({"maintenance": True, "state": self.state})

    def resume(self):
        self._maintenance = False
        self.state = C.STATE_DORMANT
        self._log("maintenance_mode", "maintenance mode OFF (simulated)")
        return ok({"maintenance": False, "state": self.state})

    def deploy_character_profile(self, profile):
        self._profiles[profile["character_id"]] = profile
        self._log("character_selected",
                  f"profile deployed {profile['character_id']} (simulated)")
        return ok({"deployed": profile["character_id"]})

    def character_profiles(self):
        return ok({"profiles": self._profiles,
                   "active_character_id": self.character_id})

    def animation_state(self, state, character_id=None):
        if character_id:
            self.character_id = character_id
        if state not in C.RUNTIME_STATES:
            return err(C.ERR_VALIDATION, "unknown state")
        prev = self.state
        self.state = state
        self._log("state_transition", f"{prev} -> {state} (simulated)")
        return ok({"state": self.state})

    def esp32_status(self):
        return ok({"connected": True, "transport": "simulated",
                   "zones": self._esp32_zones, "simulated": True})

    def esp32_simulate(self, event, params=None):
        if event not in C.ESP32_EVENTS:
            return err(C.ERR_VALIDATION, f"unknown esp32 event '{event}'")
        self._log("esp32_event", f"esp32 event: {event} (simulated)",
                  data=params or {})
        if event == "presence_detected" and self.state == C.STATE_DORMANT \
                and not self._maintenance:
            self.state = C.STATE_AWAKENING
        return ok({"event": event, "state": self.state})

    def esp32_command(self, command, zone=None, params=None):
        if command not in C.ESP32_COMMANDS:
            return err(C.ERR_VALIDATION, f"unknown command '{command}'")
        zones = [zone] if zone else C.ESP32_ZONES
        for z in zones:
            if z not in self._esp32_zones:
                return err(C.ERR_VALIDATION, f"unknown zone '{z}'")
            st = self._esp32_zones[z]
            p = params or {}
            if command == "set_scene":
                st["scene"] = p.get("scene", st["scene"])
            elif command == "set_brightness":
                st["brightness"] = p.get("brightness", st["brightness"])
            elif command == "lighting_dormant":
                st.update({"scene": "off", "brightness": 0, "effect": None})
        self._log("esp32_command", f"{command} -> {zones} (simulated)",
                  data=params or {})
        return ok({"zones": zones, "applied": True, "simulated": True})
