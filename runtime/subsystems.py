"""Runtime subsystem adapters — bridge Director cues onto the existing
engines (MediaEngine, AnimationEngine, ESP32 Coprocessor). The Director
owns orchestration; these own nothing but command translation.

audio/voice default to SimulatedSubsystem until real engines land —
they are always labeled simulated so nothing implies live capability.
"""

from shared import constants as C
from .experience_director import SimulatedSubsystem, SubsystemAdapter


class MediaSubsystem(SubsystemAdapter):
    """Display surface: play asset/category, loop, stop, black,
    animation-state changes (delegated to AnimationEngine lifecycle)."""
    name = "media"

    def __init__(self, ctx):
        self.ctx = ctx
        self._last = None

    def execute(self, cue, ctxvars):
        t = cue.get("type", "")
        p = cue.get("params") or {}
        corr = f"{ctxvars.get('_corr', '')}" if ctxvars else None
        if t == "media.black":
            self.ctx.go_dormant(corr=corr)
            return True, "black"
        if t == "media.stop":
            self.ctx.stop_playback(corr=corr)
            return True, "stopped"
        if t == "media.animation_state":
            ok_, msg = self.ctx.request_lifecycle_state(
                p.get("state"), corr=corr)
            return ok_, msg
        if t in ("media.play", "media.play_loop"):
            loop = t.endswith("loop") or bool(p.get("loop"))
            aid = p.get("asset_id")
            path = p.get("path") or (
                self.ctx.assets.path_for(aid) if aid else None)
            if not path:
                return False, f"asset missing: {aid}"
            self.ctx.play_media(path, loop=loop, asset_id=aid,
                                label=p.get("label"), corr=corr,
                                internal=True,
                                exec_id=ctxvars.get("_exec_id")
                                if ctxvars else None,
                                meta={"dialogue":
                                      bool(p.get("dialogue"))})
            if p.get("dialogue"):
                self.ctx.audio.duck_hold(cue["id"],
                                         bus=C.AUDIO_BUS_MEDIA)
            return True, f"playing {aid or path}"
        if t == "media.play_category":
            res = self.ctx.play_category(
                p.get("category"), character_id=p.get("character_id"),
                asset_id=p.get("asset_id"), loop=bool(p.get("loop")),
                selection=p.get("selection"), corr=corr, internal=True,
                exec_id=ctxvars.get("_exec_id") if ctxvars else None,
                dialogue=bool(p.get("dialogue")))
            if res.get("triggered") and p.get("dialogue"):
                self.ctx.audio.duck_hold(cue["id"],
                                         bus=C.AUDIO_BUS_MEDIA)
            return bool(res.get("triggered")), res.get("error") or \
                f"category {p.get('category')}"
        return False, f"unknown media cue {t}"

    def cancel(self, cue):
        if getattr(self.ctx, "audio", None):
            self.ctx.audio.duck_release(cue["id"])

    def is_done(self, cue):
        if cue.get("type") in ("media.play", "media.play_category"):
            st = self.ctx.media.playback_status() or {}
            done = st.get("status") in (C.PB_COMPLETED, C.PB_STOPPED,
                                        C.PB_FAILED)
            if done and getattr(self.ctx, "audio", None):
                self.ctx.audio.duck_release(cue["id"])
            return done or None
        return None

    def safe_state(self):
        try:
            self.ctx.go_dormant()
        except Exception:
            pass
        try:
            self.ctx.audio.duck_release_all()
        except Exception:
            pass


class Esp32Subsystem(SubsystemAdapter):
    """Lighting + physical effects via the ESP32 Coprocessor boundary.
    `kind` selects the cue namespace handled (lighting|physical); both
    kinds share the same coprocessor — lease/fail-safe stays on-device."""
    simulated = False

    def __init__(self, coprocessor, kind):
        self.fx = coprocessor
        self.kind = kind
        self.name = kind

    def available(self):
        if not self.fx:
            return False
        try:
            st = self.fx.status() or {}
            return st.get("connected", True) is not False
        except Exception:
            return False

    def capabilities(self):
        return {self.kind}

    def execute(self, cue, ctxvars):
        if not self.fx:
            return False, "esp32 unavailable"
        t = cue.get("type", "")
        p = cue.get("params") or {}
        zone = p.get("zone")
        if self.kind == "lighting":
            cmdmap = {"lighting.effect": "start_effect",
                      "lighting.set": "set_brightness",
                      "lighting.fade": "set_brightness",
                      "lighting.off": "lighting_dormant",
                      "lighting.zone": "set_scene",
                      "lighting.transition": "set_scene"}
            cmd = cmdmap.get(t)
            if not cmd:
                return False, f"unknown lighting cue {t}"
        else:  # physical — same coprocessor boundary
            cmdmap = {"physical.effect": "start_effect",
                      "physical.stop": "stop_effect",
                      "physical.reset": "stop_effect"}
            cmd = cmdmap.get(t)
            if not cmd:
                return False, f"unknown physical cue {t}"
        try:
            res = self.fx.send(cmd, zone=zone, params=p)
        except Exception as e:
            return False, f"coprocessor error: {e}"
        ok_ = res.get("ok", True) if isinstance(res, dict) else True
        return bool(ok_), str(res)[:120]

    def safe_state(self):
        if not self.fx:
            return
        try:
            self.fx.send("lighting_dormant")
        except Exception:
            pass
        try:
            self.fx.send("stop_effect")
        except Exception:
            pass


class AudioSubsystem(SubsystemAdapter):
    """Audio cues -> AudioEngine. Instance-tracking cues (play/loop/
    play_group) own a playback instance on their bus; control ops are
    instantaneous. Completion is reported via is_done polling or the
    audio_completed events the engine feeds the Director."""
    name = "audio"

    def __init__(self, ctx):
        self.ctx = ctx
        self.engine = ctx.audio
        self.simulated = self.engine.simulated
        self._inst_by_cue = {}              # cue.id -> instance id

    def available(self):
        return self.engine.backend.available()

    def capabilities(self):
        return {"audio"}

    def register_groups(self, groups):
        """Deploy-time hook: definition audio_groups {name: [members]}.
        Members are asset ids or {asset_id|path}; ids resolve at play
        time via the asset index."""
        for name, members in (groups or {}).items():
            resolved = []
            for m in members or []:
                if isinstance(m, dict) and m.get("path"):
                    resolved.append(m)
                elif isinstance(m, dict) and m.get("asset_id"):
                    p = self.ctx.assets.path_for(m["asset_id"])
                    resolved.append(p or m)
                else:
                    p = self.ctx.assets.path_for(m)
                    resolved.append(p or m)
            self.engine.register_group(name, resolved)

    def _resolve(self, p):
        """asset_id | clip name | path -> filesystem path + meta.
        Simulated contexts set ctx.resolve_unknown so every reference
        yields a sim:// URI instead of failing on absent files."""
        aid = p.get("asset_id")
        meta = {}
        if aid:
            meta = self.ctx.assets.get(aid) or {}
            path = self.ctx.assets.path_for(aid)
            if path:
                return path, meta
        clip = p.get("clip")
        if clip:
            for m in self.ctx.assets.list():
                if m.get("name") == clip or m.get("asset_id") == clip:
                    return self.ctx.assets.path_for(
                        m.get("asset_id") or m.get("id")), m
        if p.get("path"):
            return p["path"], meta
        if getattr(self.ctx, "resolve_unknown", False) and (aid or clip):
            return f"sim://{aid or clip}", meta
        return None, meta

    def execute(self, cue, ctxvars):
        t = cue.get("type", "")
        p = cue.get("params") or {}
        eng = self.engine
        try:
            if t in ("audio.play", "audio.loop", "audio.play_group"):
                if p.get("group") and p["group"] not in eng._groups \
                        and getattr(self.ctx, "resolve_unknown", False):
                    eng.register_group(p["group"], [
                        {"path": f"sim://group:{p['group']}",
                         "asset_id": p["group"]}])
                path, meta = self._resolve(p)
                if not path and not p.get("group"):
                    return False, f"audio source missing: " \
                        f"{p.get('asset_id') or p.get('clip')}"
                inst = eng.play(
                    source=path, bus=p.get("bus") or self._default_bus(t),
                    asset_id=p.get("asset_id") or p.get("clip"),
                    loop=t == "audio.loop" or bool(p.get("loop")),
                    gain=p.get("gain", p.get("volume", 100)),
                    duration_s=p.get("duration_s")
                        or (p.get("sim_duration_ms") or 0) / 1000.0
                        or meta.get("duration_sec"),
                    fade_in_ms=p.get("fade_in_ms", 0),
                    dialogue=bool(p.get("dialogue")
                                  or meta.get("is_dialogue")),
                    priority=p.get("priority", 0),
                    exec_id=ctxvars.get("_exec_id") if ctxvars else None,
                    owner=cue.get("id"),
                    group=p.get("group"))
                self._inst_by_cue[cue["id"]] = inst.id
                return True, f"playing {inst.label} on {inst.bus}"
            if t == "audio.stop":
                n = eng.stop(inst_id=p.get("instance"),
                             bus=p.get("bus"), exec_id=ctxvars.get(
                                 "_exec_id") if ctxvars else None,
                             fade_out_ms=p.get("fade_out_ms", 0))
                return True, f"stopped {n}"
            if t == "audio.stop_all":
                n = eng.stop_all(exec_id=ctxvars.get("_exec_id")
                                 if ctxvars else None)
                return True, f"stopped all ({n})"
            if t == "audio.pause":
                eng.pause(inst_id=p.get("instance"), bus=p.get("bus"))
                return True, "paused"
            if t == "audio.resume":
                eng.resume(inst_id=p.get("instance"), bus=p.get("bus"))
                return True, "resumed"
            if t == "audio.fade":
                eng.fade(inst_id=p.get("instance"), bus=p.get("bus"),
                         to_pct=p.get("to", 0),
                         duration_ms=p.get("duration_ms", 500),
                         stop_at_end=bool(p.get("stop_at_end")))
                return True, "fading"
            if t in ("audio.volume", "audio.set_volume"):
                eng.set_volume(p.get("bus", C.AUDIO_BUS_MASTER),
                               p.get("level", p.get("volume", 60)),
                               persist=False)
                return True, "volume set"
            if t == "audio.set_mute":
                eng.set_mute(p.get("bus", C.AUDIO_BUS_MASTER),
                             bool(p.get("muted", True)),
                             persist=False)
                return True, "mute set"
            if t == "audio.apply_preset":
                return self._apply_preset(p)
        except Exception as e:
            return False, f"audio error: {e}"
        return False, f"unknown audio cue {t}"

    def _default_bus(self, t):
        return C.AUDIO_BUS_AMBIENCE if t == "audio.loop" \
            else C.AUDIO_BUS_SFX

    def _apply_preset(self, p):
        """Preset = engine-side ducking/bus profile applied atomically."""
        preset = p.get("preset") or {}
        if isinstance(preset, str):
            profile = getattr(self.ctx, "audio_presets", {}).get(preset)
            if not profile:
                return False, f"unknown preset '{preset}'"
            preset = profile
        if preset.get("buses"):
            for bus, vol in preset["buses"].items():
                self.engine.set_volume(bus, vol, persist=False)
        if preset.get("ducking"):
            self.engine.set_ducking(preset["ducking"], persist=False)
        return True, "preset applied"

    def cancel(self, cue):
        iid = self._inst_by_cue.pop(cue.get("id"), None)
        if iid:
            self.engine.stop(inst_id=iid)

    def is_done(self, cue):
        iid = self._inst_by_cue.get(cue.get("id"))
        if iid is None:
            return None
        return self.engine.is_done(iid) or None

    def safe_state(self):
        self.engine.safe_state()
        self._inst_by_cue.clear()


class InteractionSubsystem(SubsystemAdapter):
    """Guest Interaction Engine cues -> InteractionEngine.

    `arm` opens a detection session (ack-only — the engine gates
    LISTENING on playback quiescence itself); `await` completes the cue
    when the session reaches any terminal state; `cancel` ends it.
    Scene-exit cancellation and `_safe_state_all` cancel the session —
    abort and guest-departure teardown need no special-casing.

    When the cue params carry a `responses` spec, arm/await also open a
    scene-scoped speech-recognition session ('interaction' mode): the
    speech engine classifies transcripts against the configured
    response categories and reports matches back through a lock-free
    queue; the GIE publishes the single terminal outcome. Session end —
    classified, unrecognized, timeout, cancel, abort — always closes
    the recognition session and restores global voice activation."""
    name = "interaction"

    _LISTENING_STATES = ("listening", "speech_active",
                         "end_of_speech_candidate")

    def __init__(self, ctx):
        self.ctx = ctx
        self.engine = getattr(ctx, "interaction", None)
        self._speech_session = None
        self._calib_restore_mode = None   # speech mode captured when a
        #                                   # calibration cue suspends
        #                                   # activation
        if self.engine is not None:
            self.engine.on_terminal = self._on_terminal
            self.engine.on_calibration = self._on_calibration

    @property
    def _speech(self):
        """Late binding — build_subsystems() runs before the speech
        engine is constructed; resolve on use, not at init."""
        return getattr(self.ctx, "speech", None)

    def available(self):
        return self.engine is not None

    def capabilities(self):
        return {"interaction"}

    def execute(self, cue, ctxvars):
        if not self.engine:
            return False, "interaction engine unavailable"
        t = cue.get("type", "")
        p = dict(cue.get("params") or {})
        if ctxvars and ctxvars.get("_exec_id"):
            p.setdefault("exec_id", ctxvars["_exec_id"])
        if t == "interaction.arm":
            r = self.engine.arm(p)
            if not r.get("armed"):
                return False, r.get("reason") or "arm rejected"
            self._begin_speech(p, r.get("session"))
            return True, f"armed session {r.get('session')}"
        if t == "interaction.await":
            # adopts the active/just-finished session; arms one when idle
            if self.engine.state == "idle":
                r = self.engine.arm(p)
                if not r.get("armed"):
                    return False, r.get("reason") or "arm rejected"
                self._begin_speech(p, r.get("session"))
            return True, f"awaiting session {self.engine.session}"
        if t == "interaction.cancel":
            r = self.engine.cancel("cue_cancel")
            self._end_speech("cue_cancel")
            return True, f"cancelled={r.get('cancelled')}"
        if t == "interaction.calibrate":
            # ambient measurement as an orchestrated cue — suspend
            # global voice activation for the measurement window so
            # feedback audio or chatter can't summon; restored at the
            # calibration terminal event via the on_calibration hook
            if p.get("suspend_activation", True):
                self._suspend_speech()
            r = self.engine.calibrate(p)
            if not r.get("calibrating"):
                self._restore_speech()   # never started — undo suspend
                return False, r.get("reason") or "calibration rejected"
            return True, f"calibrating (id {r.get('id')})"
        return False, f"unknown interaction cue {t}"

    # -- response-recognition session orchestration ------------------------------
    def _begin_speech(self, params, session):
        spec = params.get("responses")
        if not spec or not self._speech:
            return
        r = self._speech.begin_interaction(
            spec, session=session, exec_id=params.get("exec_id"),
            on_classify=self._on_classified,
            on_unmatched=self._on_unmatched,
            listening=lambda: self.engine.state in
            self._LISTENING_STATES)
        self._speech_session = session if r.get("started") else None

    def _on_classified(self, session, category, meta):
        """Speech-engine classify callback — invoked under the speech
        lock, so it MUST NOT take the interaction lock: queue onto the
        GIE's lock-free inbox; the engine drains it on its own tick."""
        if not self.engine:
            return
        self.engine.queue_classify(category, meta, session=session)

    def _on_unmatched(self, session, meta):
        """Completed-but-unmatched final — same lock-free contract as
        _on_classified (runs under the speech lock)."""
        if not self.engine:
            return
        self.engine.queue_unmatched(meta, session=session)

    def _on_terminal(self, state, session):
        """GIE terminal hook (fires once per session, under the
        interaction lock) — always releases the recognizer."""
        self._end_speech(f"session_{state}")

    def _end_speech(self, reason):
        if self._speech and self._speech_session is not None:
            try:
                self._speech.end_interaction(reason)
            except Exception:
                pass
        self._speech_session = None

    # -- calibration speech-mode orchestration ------------------------------------
    def _suspend_speech(self):
        """Suspend global activation for the measurement window —
        'suspended' keeps capture running (frames still reach the
        calibration sampler) while recognition is inert."""
        sp = self._speech
        if not sp:
            return
        try:
            self._calib_restore_mode = getattr(sp, "mode", None)
            if self._calib_restore_mode not in (None, "disabled",
                                                "suspended"):
                sp.set_mode("suspended")
            else:
                # already inert — nothing to restore
                self._calib_restore_mode = None
        except Exception:
            self._calib_restore_mode = None

    def _restore_speech(self):
        prev = self._calib_restore_mode
        self._calib_restore_mode = None
        sp = self._speech
        if not sp or prev is None:
            return None
        try:
            # don't fight an operator/external mode change
            if getattr(sp, "mode", None) == "suspended":
                sp.set_mode(prev)
            return getattr(sp, "mode", None)
        except Exception:
            return None

    def _on_calibration(self, outcome, result):
        """Engine calibration-terminal hook — runs UNDER the engine
        lock (bounded only); restores the prior speech activation mode
        and reports the restoration into the terminal event payload."""
        restored = self._restore_speech()
        return {"speech_restored_mode": restored} \
            if restored is not None else None

    def cancel(self, cue):
        if not self.engine:
            return
        if cue.get("type") in ("interaction.arm", "interaction.await"):
            self.engine.cancel("scene_exit")
            self._end_speech("scene_exit")
        elif cue.get("type") == "interaction.calibrate":
            # terminal event fires the on_calibration hook → speech
            # mode restoration is part of the cancelled outcome
            self.engine.cancel_calibration("scene_exit")

    def is_done(self, cue):
        if not self.engine:
            return None
        if cue.get("type") == "interaction.await":
            return self.engine.result is not None or None
        if cue.get("type") == "interaction.calibrate":
            return (not self.engine.calibrating()) or None
        return None

    def cond_ctx(self):
        if not self.engine:
            return {}
        lc = getattr(self.engine, "last_classification", None) or {}
        cout = getattr(self.engine, "calibration_outcome", None) or {}
        return {"interaction_state": self.engine.state,
                "interaction_result": self.engine.result,
                "interaction_category":
                    getattr(self.engine, "category", None),
                "interaction_text": lc.get("text"),
                "interaction_confidence": lc.get("confidence"),
                "interaction_calibrating": self.engine.calibrating(),
                "calibration_outcome": cout.get("outcome"),
                "calibration_ambient_dbfs":
                    cout.get("ambient_dbfs"),
                "calibration_reason": cout.get("reason")}

    def safe_state(self):
        if self.engine:
            self.engine.cancel("safe_state")
        self._end_speech("safe_state")


def build_subsystems(ctx):
    """Factory: real adapters where engines exist, clearly-simulated
    stubs where they don't (voice is contract-only for now)."""
    subs = {
        "media": MediaSubsystem(ctx),
        "lighting": Esp32Subsystem(ctx.esp32, "lighting"),
        "physical": Esp32Subsystem(ctx.esp32, "physical"),
        "audio": AudioSubsystem(ctx),
        "voice": SimulatedSubsystem("voice"),
        "interaction": InteractionSubsystem(ctx),
    }
    return subs
