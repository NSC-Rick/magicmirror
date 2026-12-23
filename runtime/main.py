"""Magic Mirror Runtime — entry point.

Runs standalone on the Pi (no Studio required). Loads config, wires the
state machine, media engine, animation engine, asset store, sequence
engine, ESP32 coprocessor and REST API.
"""

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "runtime"

from flask import Flask

from shared import constants as C
from .config import Config
from . import owned_procs as _procs
from .state_machine import StateMachine, InvalidTransition
from .media_engine import MediaEngine
from .asset_manager import AssetManager
from .event_manager import EventManager
from .sequence_engine import SequenceEngine
from .animation_engine import AnimationEngine
from .api import create_api
from .lifecycle import Lifecycle
from .network import NetworkMonitor
from .readiness import Readiness
from . import appliance as appliance_mod
from . import diagnostics
from . import display_commission
from . import media_recovery
from . import esp32 as esp32_mod

log = logging.getLogger("runtime")


class RuntimeContext:
    def __init__(self, config):
        self.config = config
        self._boot_mono = time.monotonic()
        self._boot_wall = time.time()
        self.events = EventManager(
            config.log_file,
            max_bytes=int(getattr(config, "log_max_mb", 0) or 0)
            * 1024 * 1024,
            backup_count=int(getattr(config, "log_backups", 0) or 0))
        # Operational resilience (v0.9): lifecycle journal first — it
        # records this boot against the previous run's termination, then
        # the PID lock guarantees one Runtime owns the mirror.
        lcfg = dict(getattr(config, "lifecycle", {}) or {})
        self.lifecycle = Lifecycle(config.media_dir, version=C.VERSION)
        if lcfg.get("single_instance", True) and \
                not self.lifecycle.acquire_lock():
            raise SystemExit(
                "another Runtime instance holds the mirror lock "
                f"({self.lifecycle._lock_file}) — refusing to compete "
                "for the display")
        self.lifecycle.record_boot()
        self.readiness = Readiness()
        ncfg = dict(getattr(config, "network", {}) or {})
        self.network = NetworkMonitor() \
            if ncfg.get("enabled", True) else None
        self.sm = StateMachine(
            timeouts=config.state_timeouts,
            on_transition=self._on_transition)
        self.readiness.record("state_machine")
        # Compositor commissioning BEFORE MediaEngine probes geometry —
        # restoring rotation here guarantees the engine measures the
        # intended framebuffer, not a transient landscape boot state.
        dcfg = dict(getattr(config, "display", {}) or {})
        try:
            self.display_os = display_commission.commission(
                config.media_dir, dcfg, config.display_env,
                apply=dcfg.get("apply_os_transform", True))
        except Exception as e:
            log.warning("display commissioning failed: %s", e)
            self.display_os = {"intended": {}, "probed": {},
                               "mismatches": [], "applied": False,
                               "verified": None, "error": str(e)}
        # Audio output resolution BEFORE MediaEngine init — the mixer
        # AND the video players must pin the same device. Resolving
        # once avoids two device_wait_s stalls and guarantees they
        # cannot disagree (defect #005: video audio followed the
        # PipeWire default while the mixer pinned the USB card).
        from .audio_engine import resolve_output_device
        self._audio_file = Path(config.media_dir) / ".audio.json"
        acfg = dict(getattr(config, "audio", {}) or {})
        saved_audio = self._load_json(self._audio_file)
        if saved_audio:                     # persisted mixer wins over
            acfg.update(saved_audio)        # the config.yaml seed
        res = resolve_output_device(acfg)
        acfg["output_resolution"] = res
        acfg["resolved_output_device"] = res["resolved"]
        config.audio = acfg
        self.audio_output_resolution = res
        usb = (res.get("info") or {}).get("usb") or {}
        ident = (f"usb {usb.get('vid')}:{usb.get('pid')}"
                 + (f"@{usb.get('devpath')}" if usb.get("devpath")
                    else "") if usb else res["spec"])
        self.readiness.record(
            "audio_output", critical=False,
            status=("ok" if (res["resolved"] or not res["spec"])
                    else "degraded"),
            detail=(f"requested {ident or 'auto'} → "
                    f"{res['resolved'] or ('waiting — commissioned '
                                           'absent' if res['spec']
                                           else 'default')}"))
        try:
            self.events.log(
                "audio_output_resolved",
                {"spec": res["spec"], "resolved": res["resolved"],
                 "usb": usb or None,
                 "reason": (res.get("info") or {}).get("reason"),
                 "probe": (res.get("info") or {}).get(
                     "endpoint_probe"),
                 "commissioned_absent": bool(res["spec"]) and
                 not res["resolved"]},
                source="audio")
        except Exception:
            pass
        # Recovery policy BEFORE MediaEngine init — a prior warm_*
        # stall must gate THIS boot's warm-up decision; waiting until
        # after init let the cycle queue anyway (rc.9 defect #003).
        self._media_recovery_eval = media_recovery.evaluate(
            media_recovery.load(self.config.media_dir),
            window_s=float(
                dict(getattr(config, "media", {}) or {})
                .get("recovery_window_s", 3600)),
            max_n=int(dict(getattr(config, "media", {}) or {})
                      .get("recovery_max", 3)))
        mcfg_boot = dict(getattr(config, "media", {}) or {})
        mcfg_boot["warm_disabled_recovery"] = \
            self._media_recovery_eval.get("warm_disable")
        config.media = mcfg_boot
        self.media = self._init_critical(
            "media_engine",
            lambda: MediaEngine(config, on_event=self._on_player_event))
        self._media_recovery_check()
        disp_ok = self.media.display_size and \
            self.display_os.get("verified") is not False
        det = f"{self.media.display_size or 'undetected'}"
        if self.display_os.get("mismatches"):
            det += ", mismatch: " + "; ".join(
                f"{m['field']} want={m['expected']} got={m['actual']}"
                for m in self.display_os["mismatches"])
        elif self.display_os.get("applied"):
            det += f" (restored: {self.display_os['apply_detail']})"
        self.readiness.record(
            "display", status=("ok" if disp_ok else "degraded"),
            detail=det)
        self.assets = self._init_critical(
            "asset_store", lambda: AssetManager(config.media_dir))
        self.sequences = self._init_critical(
            "sequence_engine",
            lambda: SequenceEngine(self.sm, self.media, self.events,
                                   self.assets))
        self.esp32 = self._init_optional(
            "esp32_coprocessor",
            lambda: esp32_mod.create_coprocessor(
                config, on_event=self._on_esp32_event,
                event_log=self.events),
            fallback=lambda: None)
        self.animations = self._init_critical(
            "animation_engine",
            lambda: AnimationEngine(
                self.sm, self.media, self.events, self.assets,
                esp32=self.esp32))
        # AudioEngine — layered buses feeding the same output device as
        # video. character_media bus level drives the libVLC video
        # player's audio so embedded dialogue ducks with the mix.
        # acfg (merged + resolved) was prepared above the media init.
        from .audio_engine import create_audio_engine
        self.audio = self._init_critical(
            "audio_engine",
            lambda: create_audio_engine(
                {"audio": config.audio},
                self.events,
                media_volume_cb=lambda pct: self.media.set_volume(pct),
                persist_cb=lambda s: self._save_json(self._audio_file, s)))
        # Readiness honesty: a simulated fallback is NEVER reported as
        # operational production audio — missing mixer deps → degraded
        # with the actionable reason (safeguard: no silent simulation).
        fb = getattr(self.audio.backend, "fallback_reason", None)
        if self.audio.backend.simulated:
            self.readiness.record(
                "audio_output", critical=False, status="degraded",
                detail=("simulated backend"
                        + (f" — {fb}" if fb else " (explicit config)")))
        elif self.audio.backend.name == "mixer":
            res = self.audio_output_resolution
            self.readiness.record(
                "audio_output", critical=False,
                status=("ok" if (res["resolved"] or not res["spec"])
                        else "degraded"),
                detail=(f"mixer → {res['resolved'] or 'default'}"
                        f" ({getattr(self.audio.backend, '_aout', 'alsa')}"
                        f" single-owner)"))
        # PoC B2 — wire embedded-clip audio into the unified mixer:
        # video-only VLC + armed predecoded sources. Late binding —
        # the media engine exists already; one call covers every
        # subsequent play path (director, sequences, API, triggers).
        self.media.attach_audio(self.audio)
        self.audio.on_event = self._on_audio_event
        self.sequences.audio = self.audio
        self.audio_presets = {}
        # Guest Interaction Engine — detection sessions + interaction.*
        # events; capture runs on provider threads, never the director.
        from .interaction import create_interaction_engine
        self._interaction_file = (Path(config.media_dir)
                                / ".interaction.json")
        icfg = dict(getattr(config, "interaction", {}) or {})
        saved_ie = self._load_json(self._interaction_file)
        if saved_ie:
            from .interaction.engine import validate_interaction_config
            clean, errs = validate_interaction_config({**icfg,
                                                       **saved_ie})
            if errs:
                log.warning("persisted interaction config invalid "
                            "(%s) — using config.yaml defaults", errs)
            else:
                icfg = clean
        self.interaction = self._init_critical(
            "interaction_engine",
            lambda: create_interaction_engine(
                icfg,
                events_log=self.events,
                on_director_event=self._on_interaction_event,
                playback_active=self._audio_surface_active,
                persist_cb=lambda s: self._save_json(
                    self._interaction_file, s)))
        # Mic capture may be simulated or physically unavailable —
        # record it separately so readiness shows voice-input health
        # without blocking the experience path.
        iprovider = getattr(self.interaction, "provider", None)
        mic_avail = iprovider and (
            getattr(iprovider, "available", lambda: not getattr(
                iprovider, "simulated", True))())
        self.readiness.record(
            "microphone",
            status=("ok" if mic_avail and not
                    getattr(iprovider, "simulated", False)
                    else "degraded"),
            critical=False,
            detail=f"provider={getattr(iprovider, 'name', '?')}"
                   f"{', simulated' if getattr(iprovider, 'simulated', False) else ''}")
        # Experience Director — orchestration on top of existing engines.
        from .experience_director import ExperienceDirector
        from .subsystems import build_subsystems
        self.director = self._init_critical(
            "experience_director",
            lambda: ExperienceDirector(
                build_subsystems(self), self.events,
                device_id=config.device_id))
        # Coordinated power-off coordinator — /remote and /api/v1 both
        # funnel through it; the worker thread owns the teardown so the
        # HTTP ack always lands before the OS is asked to power off.
        from .system_shutdown import SystemShutdown
        self.system_shutdown = SystemShutdown(self)
        # Speech Recognition Engine — offline ASR tapped off the GIE's
        # single capture stream (no second mic process). Publishes
        # speech.* events; armed mode requests activations through the
        # Director's normal start path.
        from .speech import create_speech_engine
        self._speech_file = Path(config.media_dir) / ".speech.json"
        scfg = dict(getattr(config, "speech", {}) or {})
        saved_speech = self._load_json(self._speech_file)
        saved_rules = None
        if saved_speech:
            from .speech.engine import validate_speech_config
            clean, errs = validate_speech_config(
                {**scfg, **(saved_speech.get("config") or {})})
            if errs:
                log.warning("persisted speech config invalid (%s) — "
                            "using config.yaml defaults", errs)
            else:
                scfg = clean
                if saved_speech.get("mode") and "mode" not in \
                        (saved_speech.get("config") or {}):
                    scfg["mode"] = saved_speech["mode"]
            saved_rules = saved_speech.get("rules")
        # encounter sequencing survives restart — reset is deliberate
        saved_groups = (saved_speech or {}).get("groups")
        saved_sequences = (saved_speech or {}).get("sequences")
        self.speech = self._init_optional(
            "speech_engine",
            lambda: create_speech_engine(
                scfg, rules=saved_rules,
                pcm_source=self.interaction.provider,
                events_log=self.events,
                on_director_event=self._on_speech_event,
                playback_active=self._audio_surface_active,
                experience_active=lambda: bool(
                    getattr(self, "director", None)
                    and self.director._exec is not None),
                runtime_state=lambda: self.sm.state,
                request_activation=self._speech_activation,
                groups_state=saved_groups,
                sequences=saved_sequences,
                persist_cb=lambda s: self._save_json(
                    self._speech_file, s)),
            fallback=lambda: None,
            degraded_when=lambda e: e.provider.simulated or
            not e.provider.status().get("open", True),
            degraded_detail=lambda e:
            f"provider={e.provider.name}"
            + (", simulated" if e.provider.simulated else ""))
        if getattr(self, "speech", None):
            # exec terminal events resolve pending encounter-sequence
            # selections — completed consumes the encounter; aborted /
            # faulted never silently does
            self.events.add_listener(self.speech.handle_exec_event)
        # System Health & Diagnostics Engine — runtime-owned collection;
        # persists fault journal + metrics to SQLite under media_dir and
        # keeps monitoring with Studio closed.
        hcfg = dict(getattr(config, "health", {}) or {})
        if hcfg.get("db_path") is None:
            hcfg["db_path"] = str(Path(config.media_dir) / "health.db")
        config.health = hcfg
        if hcfg.get("enabled", True):
            from .health import create_health_engine
            self.health = self._init_optional(
                "health_engine",
                lambda: create_health_engine(
                    self,
                    auto_thread=hcfg.pop("auto_thread", True),
                    now=hcfg.pop("now", None)),
                fallback=lambda: None)
        else:
            self.health = None
            self.readiness.record("health_engine", status="skipped",
                                  critical=False, detail="disabled")

        # Playback-integrity diagnostic — passive compositor darkness
        # probe (optional, disabled by default; diagnostics only).
        bpcfg = dict(getattr(config, "black_probe", {}) or {})
        self.black_probe = None
        if bpcfg.get("enabled"):
            from .black_probe import BlackProbe
            try:
                self.black_probe = BlackProbe(
                    bpcfg, events_log=self.events,
                    context_cb=self._probe_context,
                    display_env=getattr(config, "display_env", None))
                self.black_probe.start()
            except Exception as e:
                log.warning("black_probe init failed: %s", e)
                self.black_probe = None
                self.readiness.record("black_probe", status="failed",
                                      critical=False, detail=str(e))

        # Execution Run Reports (v0.10 observability) — an EventManager
        # listener assembles one canonical record per execution; the
        # recorder's writer thread owns ALL I/O so producer callbacks
        # (media drain, audio pump, mic capture) never touch disk.
        from .reporting import (ExecutionRecorder, ReportStore,
                                REPORTING_DEFAULTS, config_snapshot,
                                environment_snapshot, final_state,
                                asset_manifest)
        rcfg = dict(REPORTING_DEFAULTS,
                    **(dict(getattr(config, "reporting", {}) or {})))
        self._env_cache = {}
        store = None
        try:
            store = ReportStore(
                config.media_dir,
                max_reports=rcfg["retention_reports"],
                max_bytes=int(rcfg["max_storage_mb"]) * 1024 * 1024)
            recovered = store.recover()
            if recovered:
                self.events.log(
                    "reports_recovered",
                    f"{len(recovered)} interrupted report(s) recovered",
                    severity="warning", device_id=config.device_id,
                    data={"exec_ids": recovered})
        except Exception as e:
            log.warning("report store unavailable — in-memory only: %s",
                        e)
        self.reports = ExecutionRecorder(
            store=store, config=rcfg, events=self.events,
            providers={
                "device_id": lambda: config.device_id,
                "character_id":
                    lambda: getattr(self, "active_character", None),
                "uptime": lambda: round(
                    time.monotonic() - self._boot_mono, 1),
                "simulated": lambda: bool(
                    getattr(self.media.backend, "simulated", False)
                    and getattr(self.audio.backend, "simulated", False)),
                "config": lambda: config_snapshot(self),
                "environment":
                    lambda: environment_snapshot(self, self._env_cache),
                "final_state": lambda eid=None: final_state(self, eid),
                "av": lambda: (lambda av: av.snapshot() if av else None)(
                    getattr(self.media, "_av", None)),
                "audio": lambda: self.audio.snapshot(),
                "mixer_stats": lambda: (
                    (self.audio.snapshot().get("mixer") or {})
                    .get("stats")),
                "mixer_window_reset": lambda: (
                    self.audio.reset_exec_window()
                    if getattr(self.audio, "reset_exec_window", None)
                    else None),
                "definition": lambda eid:
                    (self.director._defs or {}).get(eid),
                "assets": lambda dfn: asset_manifest(self, dfn),
            })

        self.active_character = None
        self.experiences = {}
        self._exp_file = Path(config.media_dir) / ".experiences.json"
        self._profiles_file = Path(config.media_dir) / ".profiles.json"
        self._display_file = Path(config.media_dir) / ".display.json"
        self._last_command = None
        self._load_experiences()
        self._load_profiles()
        self._load_display_config()
        self._record_experience_readiness()

        self.events.log("runtime_startup",
                        f"{C.RUNTIME_NAME} {C.VERSION} started",
                        device_id=config.device_id,
                        data={"backend": self.media.backend.name,
                              "orientation": config.orientation,
                              "display": self.media.display_size,
                              "esp32": getattr(self.esp32, "name", "none"),
                              "restarts": self.lifecycle.status()
                                        .get("restarts"),
                              "last_termination": self.lifecycle.status()
                                        .get("last_termination")})
        self.sm.transition(C.STATE_DORMANT, "startup complete")
        # Establish the persistent black surface immediately at boot.
        self.media.black()
        # Heartbeat for the independent black-display guard + first
        # network sample so health has a baseline immediately.
        self.lifecycle.start_heartbeat()
        if self.network:
            try:
                self.network.sample()
            except Exception:
                pass
        self.readiness.record(
            "appliance_mode", status="ok", critical=False,
            detail=appliance_mod.read_mode(config.media_dir))

    # -- media executor recovery (v0.9.0-rc.2) ----------------------------------

    def _media_recovery_check(self):
        """Boot-time stall bookkeeping: apply prior-crash policy before
        any playback. A warm_* stall disables boot warm-up; >= recovery_
        max stalls in the window puts the subsystem on a recovery hold
        (readiness degraded, operator attention) instead of crash-looping.
        """
        mcfg = dict(getattr(self.config, "media", {}) or {})
        ev = getattr(self, "_media_recovery_eval", None)
        if ev is None:
            ev = media_recovery.evaluate(
                media_recovery.load(self.config.media_dir),
                window_s=float(mcfg.get("recovery_window_s", 3600)),
                max_n=int(mcfg.get("recovery_max", 3)))
        # effective warm-up state — report what actually ran (rc.9:
        # warm-up defaults OFF; recovery history forces it off
        # regardless of config).
        ev["warmup_configured"] = bool(mcfg.get("player_warmup"))
        ev["warmup_effective"] = (
            ev["warmup_configured"] and not ev["warm_disable"])
        self.media_recovery = ev
        backend = getattr(self.media, "backend", None)
        if ev["warm_disable"] and backend is not None:
            backend._warm_disabled = True
        warm_det = ("warm-up=" +
                    ("on" if ev["warmup_effective"]
                     else ("off(config)" if not ev["warmup_configured"]
                           else "off(recovery)")))
        if ev["hold"]:
            self.readiness.record(
                "media_recovery", status="degraded", critical=False,
                detail=(f"{ev['recent_stalls']} executor stalls in "
                        f"window — recovery hold; inspect "
                        f"logs/appliance_diag.sh; {warm_det}"))
            log.error("media recovery HOLD: %d executor stalls in "
                      "window — warm_up=%s",
                      ev["recent_stalls"], ev["warm_disable"])
        else:
            self.readiness.record(
                "media_recovery", status="ok", critical=False,
                detail=(f"{ev['recent_stalls']} stalls in window; "
                        f"{warm_det}"))

    def _media_executor_fatal(self, snapshot):
        """Unrecoverable executor deadlock: best-effort bookkeeping,
        then os._exit(70) so systemd restarts a clean process (the
        black guard keeps the surface dark).

        Termination ordering is INVERTED vs rc.2–rc.8: the executor
        already armed an unconditional hard-cap os._exit BEFORE this
        callback ran — so each bookkeeping step here is independently
        logged (never silently swallowed) and can never prevent or
        delay process termination. os._exit bypasses atexit — native
        teardown may itself wedge on the same lock."""
        snap = snapshot or {}
        cmd = snap.get("command") or "unknown"
        log.critical("media executor fatal ('%s') — bookkeeping then "
                     "os._exit(70); watchdog grace is the backstop",
                     cmd)
        for name, fn in (
                ("readiness",
                 lambda: self.readiness.record(
                     "media_engine", status="failed", critical=True,
                     detail=f"executor deadlocked in '{cmd}'")),
                ("recovery_journal",
                 lambda: media_recovery.record_stall(
                     self.config.media_dir, cmd)),
                ("event_log",
                 lambda: self.events.log(
                     "media_executor_fatal",
                     f"executor deadlocked in '{cmd}' — "
                     "runtime restarting",
                     device_id=self.config.device_id,
                     data={"command": cmd,
                           "backend": snap.get("backend")})),
                ("lifecycle",
                 lambda: self.lifecycle.mark_exit(
                     f"media_executor_stall:{cmd}"))):
            try:
                fn()
            except Exception:
                log.exception("fatal bookkeeping '%s' failed — "
                              "termination unaffected", name)
        os._exit(70)

    # -- init helpers (v0.9 readiness) -----------------------------------------

    def _init_critical(self, name, factory):
        """A critical component: failure marks readiness failed AND
        re-raises — the mirror can't run without it; the supervisor
        restarts the process."""
        try:
            comp = factory()
        except Exception as e:
            log.error("critical component '%s' failed to init: %s",
                      name, e, exc_info=True)
            self.readiness.record(name, status="failed",
                                  critical=True, detail=str(e))
            raise
        self.readiness.record(name)
        return comp

    def _init_optional(self, name, factory, fallback=None,
                       degraded_when=None, degraded_detail=None):
        """An optional/degradable component: failure marks readiness
        failed but returns a safe fallback — an unavailable ESP32,
        missing vosk or a dead sensor must never block a local
        experience."""
        try:
            comp = factory()
        except Exception as e:
            log.error("optional component '%s' failed to init: %s",
                      name, e, exc_info=True)
            self.readiness.record(name, status="failed",
                                  critical=False, detail=str(e))
            return fallback() if fallback else None
        if degraded_when and degraded_when(comp):
            self.readiness.record(
                name, status="degraded", critical=False,
                detail=degraded_detail(comp) if degraded_detail
                else "degraded")
        else:
            self.readiness.record(name, status="ok", critical=False)
        return comp

    # -- resilience reporting -----------------------------------------------------

    def readiness_report(self):
        r = self.readiness.report()
        r["appliance"] = appliance_mod.status(self.config.media_dir)
        r["media_recovery"] = getattr(self, "media_recovery", None)
        es = getattr(getattr(self.media, "backend", None),
                     "executor_state", None)
        r["media_executor"] = es() if es else None
        return r

    # -- state / player events -------------------------------------------------

    def _on_transition(self, prev, new, reason):
        self.events.log("state_transition", f"{prev} -> {new}",
                        device_id=self.config.device_id,
                        data={"from": prev, "to": new, "reason": reason})
        # Animation engine reacts to lifecycle states.
        self.animations.on_state_entered(new, self.active_character)

    def _on_player_event(self, name, snapshot):
        etype = {"playing": "playback_started", "ended": "playback_completed",
                 "stopped": "playback_stopped", "error": "playback_failed",
                 "loop_boundary": "media.loop_boundary",
                 "identity_mismatch": "media.identity_mismatch",
                 "executor_stall": "media_executor_stall",
                 "executor_fatal": "media_executor_fatal"}.get(name)
        if name == "executor_fatal":
            self._media_executor_fatal(snapshot)
        if etype:
            self.events.log(etype, f"{name}: {snapshot.get('asset_name')}",
                            device_id=self.config.device_id,
                            data={"backend": snapshot.get("backend"),
                                  "status": snapshot.get("status"),
                                  "asset_name": snapshot.get("asset_name"),
                                  "asset_id": snapshot.get("asset_id"),
                                  "player": snapshot.get("player_session"),
                                  "session": snapshot.get("player_session"),
                                  "gen": snapshot.get("generation"),
                                  "exec_id": snapshot.get("exec_id"),
                                  "item_index": snapshot.get("item_index"),
                                  "loop": snapshot.get("loop"),
                                  "loop_iterations":
                                      snapshot.get("loop_iterations"),
                                  "playback_mode":
                                      snapshot.get("playback_mode"),
                                  "expected_item":
                                      snapshot.get("expected_item"),
                                  "observed_item":
                                      snapshot.get("observed_item"),
                                  "mismatch_ms":
                                      snapshot.get("mismatch_ms"),
                                  "position_ms": snapshot.get("position_ms"),
                                  "duration_ms": snapshot.get("duration_ms"),
                                  "vout_mapped": snapshot.get("vout_mapped"),
                                  "error": snapshot.get("last_error")})
            # media events feed active cue completions — queued: the
            # media drain thread must never wait on director._lock
            self.director.enqueue_event(
                {"type": etype, "source": "media",
                 "data": {"status": snapshot.get("status"),
                          "asset_name": snapshot.get("asset_name")}})
            # terminal playback events start the echo-suppression window
            if name in ("ended", "stopped", "error"):
                self.interaction.notify_playback_event(name)
                if getattr(self, "speech", None):
                    self.speech.notify_playback_event(name)
                self._restore_unowned_wake(snapshot)

    def _restore_unowned_wake(self, snapshot):
        """Playback-owned wake return. play_media / play_category lift
        DORMANT→AWAKENING so a clip presents on an awake mirror, but for
        a standalone (non-director) play nothing ever handed the state
        back — AWAKENING has no timeout and no director owner, so the
        mirror sat orphaned and dormant-gated voice activation rejected
        every summon (R0377–R0380). On a terminal playback event, hand
        the state back when no lifecycle owner is active."""
        if self.sm.state != C.STATE_AWAKENING:
            return
        gen = snapshot.get("generation")
        if gen is not None and gen != self.media.tracker.generation:
            return                  # superseded event — a newer play owns it
        if self.director._exec is not None:
            return                  # an experience owns the lifecycle
        from .interaction.engine import ACTIVE_STATES
        if getattr(self.interaction, "state", None) in ACTIVE_STATES:
            return                  # a guest-interaction session owns the wake
        try:
            self.sm.transition(C.STATE_DORMANT,
                               "playback finished — no owner")
        except InvalidTransition:
            pass

    def _probe_context(self):
        """BlackProbe correlation context — tracker + lifecycle snapshot.
        Cheap locked reads only; called from the probe's own thread."""
        t = self.media.tracker.snapshot()
        ex = getattr(self.director, "_exec", None)
        return {"state": self.sm.state,
                "exec_id": t.get("exec_id"),
                "scene_id": (ex or {}).get("scene_id"),
                "cue_id": (ex or {}).get("cue_id"),
                "asset_id": t.get("asset_id"),
                "asset_name": t.get("asset_name"),
                "status": t.get("status"),
                "internal": self.media.tracker.internal,
                "vout_mapped": t.get("vout_mapped"),
                "loop": t.get("loop"),
                "generation": t.get("generation"),
                "item_index": t.get("item_index")}

    def _on_audio_event(self, etype, message, data=None):
        """AudioEngine events → log + Director (cue completions etc.)."""
        self.events.log(etype, message, device_id=self.config.device_id,
                        source="audio", data=data or {})
        if etype in ("audio_completed", "audio_failed", "audio_stopped"):
            self.director.enqueue_event(
                {"type": etype, "source": "audio", "data": data or {}})
            self.interaction.notify_playback_event(etype)
            if getattr(self, "speech", None):
                self.speech.notify_playback_event(etype)

    def _on_interaction_event(self, evt):
        """GIE event → Director — QUEUED ingest: the capture/ticker
        thread must never block on director._lock (a mid-dispatch tick
        holding it was the Interaction Lab arm timeout)."""
        try:
            self.director.enqueue_event(evt)
        except Exception:
            pass

    def _on_speech_event(self, evt):
        """Speech engine event → Director — same bounded contract as
        the GIE feed (recognition worker thread)."""
        self._on_interaction_event(evt)

    def _speech_activation(self, experience_id, context=None):
        """Voice-activation path into the Director — the same start()
        the /experiences/start endpoint uses; the outcome is returned
        for the activation journal."""
        from .experience_director import DirectorError
        ctx = context or {}
        trigger = {"kind": "voice_activation",
                   "source": ctx.get("rule_id") or ctx.get("rule")}
        if ctx.get("sequence"):
            # summoning-sequence invocation — the Run Report records
            # which encounter this was in the arc
            trigger["sequence"] = ctx["sequence"]
        if ctx.get("theatrical"):
            trigger["theatrical"] = True
        try:
            res = self.director.start(
                experience_id, scene_id=ctx.get("scene_id"),
                trigger=trigger)
            return {"outcome": "activated", **(res or {})}
        except DirectorError as e:
            return {"outcome": "rejected", "reason": e.code,
                    "message": str(e)}
        except Exception as e:
            return {"outcome": "rejected", "reason": "error",
                    "message": str(e)}

    def _audio_surface_active(self):
        """Character dialogue is sounding (or armed to sound) — guest
        detection stays suppressed while the mirror is talking.
        Silent and non-dialogue media do NOT suppress: a listening
        loop must not hold the microphone closed (R0001/R0053
        commissioning). The suppression flag rides on the audio
        instance — declared dialogue clips, voice-bus speech and
        unflagged manual audio suppress; ambience/music/non-dialogue
        media audio do not."""
        try:
            t = self.media.tracker
            if t.status in (C.PB_STARTING, C.PB_PAUSED) and t.dialogue:
                return True
        except Exception:
            pass
        try:
            return any(
                getattr(i, "suppress_detection", True) and
                i.state in ("starting", "playing", "paused")
                for i in self.audio._instances.values())
        except Exception:
            return False

    def _on_esp32_event(self, name, params):
        """Inbound coprocessor sensor event → state machine stimulus."""
        if self.sm.state == C.STATE_MAINTENANCE:
            return  # maintenance suppresses sensor-driven wake
        mapped = {"presence_detected": "presence",
                  "presence_cleared": "presence_lost",
                  "motion_detected": "motion",
                  "ambient_light_changed": "ambient_light",
                  "button_pressed": "button"}.get(name, name)
        self.handle_simulated_event(mapped, params)

    # -- media ops ----------------------------------------------------------

    def shutdown(self, budget_s=12.0):
        """Bounded graceful teardown — SIGTERM/systemd-stop path. Every
        step runs in a daemon thread joined against a per-step cap AND
        the total budget so a wedged native call cannot push the
        process past TimeoutStopSec (15 s); an abandoned step just
        logs (its daemon thread dies with the process, and the media
        executor watchdog owns the truly-wedged native case).
        Order: safe-state cues → audio children (ffmpeg/aplay) → video
        surface/players → mic capture."""
        if getattr(self, "_shutdown_done", False):
            return getattr(self, "_shutdown_results", None)
        self._shutdown_done = True
        results = {}
        deadline = time.monotonic() + max(1.0, float(budget_s))
        steps = [
            ("director", 2.0,
             lambda: self.director.shutdown()),
            ("animations", 0.5,
             lambda: self.animations.suspend(True)),
            ("sequences", 1.0,
             lambda: self.sequences.stop()),
            ("black_probe", 1.0,
             lambda: getattr(self, "black_probe", None)
             and self.black_probe.stop()),
            # audio BEFORE media — releases the predecoded sources and
            # kills the ffmpeg/aplay children while the vout unwinds.
            ("audio", 4.0,
             lambda: self.audio.shutdown()),
            ("media", 4.0,
             lambda: self.media.shutdown(grace_s=3.5)),
            # owned-child sweep — SIGTERM/SIGKILLs any tracked child
            # (cvlc/ffmpeg/aplay) the graceful steps missed. No locks
            # involved: the orphaned-cvlc-on-systemd-stop fix.
            ("owned_children", 2.5,
             lambda: _procs.REGISTRY.sweep(grace_s=2.0)),
            ("speech", 1.5,
             lambda: getattr(self.speech, "shutdown",
                             lambda: None)()),
            ("interaction", 2.0,
             lambda: self.interaction.shutdown()),
            # LAST — closes + persists any open execution records after
            # every other subsystem's terminal events have been logged.
            ("reports", 1.5,
             lambda: self.reports.shutdown()),
        ]
        for name, cap, fn in steps:
            rem = min(cap, deadline - time.monotonic())
            if rem <= 0:
                log.warning("shutdown: budget exhausted before '%s'",
                            name)
                results[name] = "skipped_budget"
                break
            err = []
            def _run(f=fn, err=err):
                try:
                    f()
                except Exception as e:
                    err.append(e)
            t = threading.Thread(target=_run, daemon=True,
                                 name=f"shutdown-{name}")
            t.start()
            t.join(timeout=rem)
            if t.is_alive():
                log.warning("shutdown: '%s' exceeded %.1fs cap — "
                            "abandoned", name, rem)
                results[name] = "abandoned"
            elif err:
                log.warning("shutdown: '%s' failed: %s", name, err[0])
                results[name] = f"failed: {err[0]}"
            else:
                results[name] = "ok"
        self._shutdown_results = results
        log.info("runtime shutdown complete (%.1fs of %.1fs budget)",
                 time.monotonic() - (deadline - budget_s), budget_s)
        return results

    @property
    def shutdown_pending(self):
        """True once an operator system-shutdown has been accepted —
        launch paths (API, voice activation, summoning) check this to
        reject new work while the mirror powers down."""
        return bool(getattr(self, "system_shutdown", None)
                    and self.system_shutdown.pending)

    def set_av_sync_ms(self, ms):
        """Live lip-sync calibration — updates the AvLink compensation
        and persists via .audio.json (commissioned per hardware)."""
        ms = self.audio.set_av_sync_ms(ms)
        av = getattr(self.media, "_av", None)
        if av is not None:
            av.set_av_sync_ms(ms)
        self.config.audio["av_sync_ms"] = ms
        self.events.log("av_sync_calibrated", f"av_sync_ms={ms}",
                        device_id=self.config.device_id,
                        data={"av_sync_ms": ms})
        return ms

    def play_media(self, path, loop=False, media_type=None, label=None,
                   asset_id=None, meta=None, corr=None, internal=False,
                   exec_id=None):
        """Playback — suspends the animation engine so commands and
        auto-animation never fight over the surface. internal=True marks
        director-owned playback (experience cues): orchestrated plays must
        not abort the experience they belong to — only external operator
        overrides do."""
        self.animations.suspend(True)
        self.sequences.stop()
        if not internal:
            self.director.abort("manual playback superseded experience")
        # end_black=not internal: a clip owned by the experience holds
        # its final frame until the next scene's media maps (PoC C
        # in-vout advance) — clip completion inside an experience must
        # never imply visual dormancy. Manual plays still return to
        # black; dormancy/stop/failure black explicitly.
        self.media.play(path, loop=loop, media_type=media_type,
                        asset_id=asset_id, asset_name=label, meta=meta,
                        end_black=not internal, exec_id=exec_id)
        if self.sm.state == C.STATE_DORMANT:
            try:
                self.sm.transition(C.STATE_AWAKENING, "playback start")
            except InvalidTransition:
                pass
        self.sm.context["current_asset"] = asset_id or label or path
        self.events.log("playback_started", f"playing {label or path}",
                        device_id=self.config.device_id, correlation_id=corr,
                        data={"loop": loop, "internal": bool(internal),
                              "asset_id": asset_id, "exec_id": exec_id,
                              "gen": self.media.tracker.generation,
                              "backend": self.media.backend.name})

    def play_category(self, category, character_id=None, asset_id=None,
                      loop=False, selection=None, corr=None,
                      internal=False, dialogue=None, exec_id=None):
        """Category trigger — like play_media but the animation engine
        picks the clip (auto/manual asset selection). internal=True marks
        director-owned playback (experience cues) — it must not abort the
        experience it belongs to."""
        self.animations.suspend(True)
        self.sequences.stop()
        if not internal:
            self.director.abort("manual category trigger superseded")
        cid = character_id or self.active_character
        result = self.animations.trigger_category(
            category, character_id=cid, asset_id=asset_id, loop=loop,
            selection=selection, corr=corr, internal=internal,
            dialogue=dialogue, exec_id=exec_id)
        if result.get("triggered"):
            self.sm.context["current_asset"] = result["asset_id"]
            if self.sm.state == C.STATE_DORMANT:
                try:
                    self.sm.transition(C.STATE_AWAKENING, "category trigger")
                except InvalidTransition:
                    pass
            self.events.log("playback_started",
                            f"category {category}: {result['asset_name']}",
                            device_id=self.config.device_id,
                            correlation_id=corr,
                            data={"category": category,
                                  "asset_id": result["asset_id"],
                                  "loop": result["loop"],
                                  "exec_id": exec_id,
                                  "gen": self.media.tracker.generation,
                                  "internal": bool(internal)})
        return result

    def update_asset_meta(self, asset_id, meta, corr=None):
        """Metadata-only sync from Studio — updates the asset index and
        reconciles deployed profile libraries so a category/character
        reassignment can't leave stale references."""
        entry = self.assets.update_meta(asset_id, meta)
        if not entry:
            return None
        result = self.animations.reconcile_asset_meta(
            asset_id, entry.get("meta") or {})
        self.save_profiles()
        self.events.log("asset_transfer",
                        f"asset {asset_id} metadata updated",
                        device_id=self.config.device_id, correlation_id=corr,
                        data={"meta": meta,
                              "reconciled": result["reconciled"]})
        return {"asset_id": asset_id, "meta": entry["meta"],
                "reconciled": result["reconciled"]}

    def stop_playback(self, corr=None):
        self.media.stop()
        self.sm.context["current_asset"] = None
        self.events.log("playback_stopped", "playback stopped",
                        device_id=self.config.device_id, correlation_id=corr)

    def go_dormant(self, corr=None):
        self.sequences.stop()
        self.animations.resume_animation()
        self.animations.interrupt()
        result = self.media.black()
        self.sm.context["current_asset"] = None
        if self.sm.state != C.STATE_DORMANT:
            self.sm.force(C.STATE_DORMANT, "return to black")
        self.events.log("playback_stopped", "display black, dormant",
                        device_id=self.config.device_id, correlation_id=corr,
                        data=result)
        return result

    # -- maintenance mode ------------------------------------------------------

    @property
    def maintenance(self):
        return self.sm.state == C.STATE_MAINTENANCE

    def enter_maintenance(self, corr=None):
        self.sequences.stop()
        self.director.set_maintenance(True)
        self.animations.interrupt()
        self.media.release_surface()          # desktop becomes accessible
        if self.sm.state != C.STATE_MAINTENANCE:
            self.sm.force(C.STATE_MAINTENANCE, "maintenance requested")
        result = {"surface_released": self.media._surface_released,
                  "sensor_wake": "suppressed"}
        self.events.log("maintenance_mode", "maintenance mode ON",
                        device_id=self.config.device_id, correlation_id=corr,
                        data=result)
        return result

    def exit_maintenance(self, corr=None):
        black = self.media.black()            # restore persistent black surface
        self.director.set_maintenance(False)
        self.animations.resume_animation()
        if self.sm.state != C.STATE_DORMANT:
            self.sm.force(C.STATE_DORMANT, "resume mirror operation")
        result = {"surface_released": self.media._surface_released,
                  "black": black.get("black"),
                  "surface": black.get("surface")}
        self.events.log("maintenance_mode", "maintenance mode OFF",
                        device_id=self.config.device_id, correlation_id=corr,
                        data=result)
        return result

    # -- events -----------------------------------------------------------------

    def handle_simulated_event(self, name, params, corr=None):
        if self.sm.state == C.STATE_MAINTENANCE:
            return {"event": name, "state": self.sm.state,
                    "suppressed": "maintenance"}
        self.events.log("simulated_event", f"simulated event: {name}",
                        device_id=self.config.device_id,
                        correlation_id=corr, data=params)
        # normalized feed into the Director (sensor + system events)
        normalized = {"presence": "presence_detected",
                      "motion": "motion_detected",
                      "wake": "presence_detected"}.get(name, name)
        self.director.handle_event(
            {"type": normalized, "source": "sensor", "data": params or {},
             "id": corr})
        if name in ("presence", "presence_detected") and \
                self.sm.state == C.STATE_DORMANT:
            self.sm.transition(C.STATE_AWAKENING, "presence detected")
        elif name == "presence_lost" and self.sm.state == C.STATE_IDLE:
            try:
                self.sm.transition(C.STATE_DEPARTING, "presence lost")
            except InvalidTransition:
                pass
        elif name == "wake" and self.sm.state == C.STATE_DORMANT:
            self.sm.transition(C.STATE_AWAKENING, "wake event")
        return {"event": name, "state": self.sm.state}

    # -- animation lifecycle requests ---------------------------------------------

    def request_lifecycle_state(self, target, corr=None):
        """Drive a lifecycle transition (used by Studio + animation tests)."""
        if self.sm.state == C.STATE_MAINTENANCE:
            return False, "in maintenance mode"
        self.animations.resume_animation()
        try:
            if self.sm.can(target):
                self.sm.transition(target, "lifecycle request")
            else:
                self.sm.force(target, "lifecycle request (forced)")
        except InvalidTransition as e:
            return False, str(e)
        return True, self.sm.state

    # -- experiences -----------------------------------------------------------

    def _load_experiences(self):
        try:
            self.experiences = json.loads(self._exp_file.read_text())
        except (OSError, ValueError):
            self.experiences = {}
        # re-arm directed definitions — runtime works without Studio
        for exp in list(self.experiences.values()):
            if isinstance(exp, dict) and "scenes" in exp:
                try:
                    self.director.deploy(exp)
                except Exception:
                    pass

    def save_experiences(self):
        try:
            self._exp_file.write_text(json.dumps(self.experiences, indent=2))
        except OSError:
            pass

    def _record_experience_readiness(self):
        """Post-boot verdict: experiences restored + local assets
        verified. Missing assets degrade readiness honestly instead of
        failing silently at first activation."""
        missing = []
        deployed = len(self.experiences)
        for exp in self.experiences.values():
            if not isinstance(exp, dict):
                continue
            for sc in exp.get("scenes") or []:
                for cue in sc.get("cues") or []:
                    aid = (cue.get("params") or {}).get("asset_id") or \
                        cue.get("asset_id")
                    if aid and not self.assets.get(aid):
                        missing.append(aid)
        status = "ok" if deployed and not missing else \
            ("degraded" if missing else "ok")
        self.readiness.record(
            "experiences", status=status, critical=False,
            detail=f"{deployed} armed" +
                   (f", missing assets: {sorted(set(missing))}"
                    if missing else ""))

    # -- small persisted-state helpers (.audio.json / .interaction.json) --------

    def _load_json(self, path):
        """Return dict from a persisted-state file, or None. Missing and
        corrupt files fall back to code defaults — never fatal."""
        try:
            data = json.loads(path.read_text())
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _save_json(self, path, payload):
        try:
            path.write_text(json.dumps(payload, indent=2))
        except OSError:
            pass

    # -- character profiles -------------------------------------------------------

    def _load_profiles(self):
        try:
            for p in json.loads(self._profiles_file.read_text()):
                self.animations.deploy_profile(p)
        except (OSError, ValueError):
            pass

    def save_profiles(self):
        try:
            data = list(self.animations.profiles.values())
            self._profiles_file.write_text(json.dumps(data, indent=2))
        except OSError:
            pass

    # -- display config ------------------------------------------------------------

    def _load_display_config(self):
        try:
            saved = json.loads(self._display_file.read_text())
            self.media.set_display_config(saved)
        except (OSError, ValueError):
            pass

    def save_display_config(self):
        try:
            self._display_file.write_text(
                json.dumps(self.media.display_cfg, indent=2))
        except OSError:
            pass

    # -- system -----------------------------------------------------------------

    def diag(self):
        return diagnostics.collect(self.config.media_dir)

    def display_status(self):
        return {"detected": diagnostics.probe_display(
                    self.config.display_env),
                "commission": getattr(self, "display_os", None),
                "configured": self.media.display_cfg,
                "size": self.media.display_size,
                "surface_released": self.media._surface_released,
                "fullscreen": self.media.display_cfg.get("fullscreen"),
                "scaling_mode": self.media.display_cfg.get("scaling_mode"),
                "backend": self.media.backend.name,
                "prebake": self.media.prebake_status(),
                "backend_geometry": getattr(self.media.backend,
                                            "last_geometry", None),
                "playback": self.media.tracker.status}

    def request_restart(self):
        """Graceful in-process restart: stop playback, reset to dormant.
        A full process restart is handled by systemd (Restart=always)."""
        self.director.abort("runtime restart")
        self.go_dormant()
        self.sm.force(C.STATE_INITIALIZING, "restart requested")
        self.sm.transition(C.STATE_DORMANT, "restart complete")
        self.events.log("runtime_startup", "runtime restarted (soft)",
                        device_id=self.config.device_id)


def create_app(config=None):
    config = config or Config.load()
    ctx = RuntimeContext(config)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = \
        int(config.max_upload_mb) * 1024 * 1024
    app.register_blueprint(create_api(ctx))
    # Magic Mirror Remote (Sprint 1A) — mobile operator console at
    # /remote. Session secret derives from api_token: sessions survive
    # runtime restarts and invalidate when the credential rotates.
    # Cookie auth on /api/v1 requires the per-session CSRF header for
    # mutating verbs (see remote.remote_session_ok).
    import hashlib
    from datetime import timedelta
    from .remote import create_remote
    app.secret_key = hashlib.sha256(
        ("mm-remote-session|" + config.api_token).encode()).hexdigest()
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
        hours=int(dict(getattr(config, "remote", {}) or {})
                  .get("session_hours", 12)))
    app.register_blueprint(create_remote(ctx))
    ctx.readiness.record("http_api")
    ctx.readiness.record("remote_console", critical=False,
                         detail="operator console at /remote")
    app.ctx = ctx
    return app


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # Routine 200/304 access lines drown operational signal in the
    # journal — Studio + Remote poll /status and /health on cadence.
    # Errors (4xx/5xx + tracebacks) still surface.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    # `kill -USR1 <pid>` dumps every thread's Python stack to stderr
    # (journald) — zero-dependency deadlock forensics for the Pi.
    try:
        import faulthandler, signal
        sig = getattr(signal, "SIGUSR1", None)
        if sig is not None:                      # POSIX only
            faulthandler.register(sig)
            log.info("faulthandler armed: kill -USR1 dumps thread stacks")
    except Exception:
        pass
    config = Config.load()
    if getattr(config, "_token_ephemeral", False):
        log.warning("No api_token configured — generated an ephemeral "
                    "development token. Set api_token in config.yaml or "
                    "MM_API_TOKEN for real devices.")
        log.warning("Ephemeral token for this session: %s", config.api_token)
    app = create_app(config)
    # Clean-exit journaling + bounded teardown: SIGTERM (systemd
    # stop/restart), SIGINT and interpreter exit mark .lifecycle.json,
    # then ctx.shutdown releases the audio children (ffmpeg/aplay), the
    # video surface and the mic inside TimeoutStopSec so a restart
    # never inherits an orphaned PCM holder or zombie decoder.
    from .lifecycle import install_shutdown_hooks
    install_shutdown_hooks(app.ctx.lifecycle,
                           shutdown_fn=app.ctx.shutdown)
    log.info("Runtime listening on %s:%s (backend=%s)",
             config.host, config.port, app.ctx.media.backend.name)
    app.run(host=config.host, port=config.port, debug=False,
            threaded=True)


if __name__ == "__main__":
    main()
