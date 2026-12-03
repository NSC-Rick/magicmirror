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
                                label=p.get("label"), corr=corr)
            return True, f"playing {aid or path}"
        if t == "media.play_category":
            res = self.ctx.play_category(
                p.get("category"), character_id=p.get("character_id"),
                asset_id=p.get("asset_id"), loop=bool(p.get("loop")),
                selection=p.get("selection"), corr=corr)
            return bool(res.get("triggered")), res.get("error") or \
                f"category {p.get('category')}"
        return False, f"unknown media cue {t}"

    def is_done(self, cue):
        if cue.get("type") in ("media.play", "media.play_category"):
            st = self.ctx.media.playback_status() or {}
            return st.get("status") in (C.PB_COMPLETED, C.PB_STOPPED,
                                        C.PB_FAILED) or None
        return None

    def safe_state(self):
        try:
            self.ctx.go_dormant()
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


def build_subsystems(ctx):
    """Factory: real adapters where engines exist, clearly-simulated
    stubs where they don't (audio/voice are contract-only for now)."""
    subs = {
        "media": MediaSubsystem(ctx),
        "lighting": Esp32Subsystem(ctx.esp32, "lighting"),
        "physical": Esp32Subsystem(ctx.esp32, "physical"),
        "audio": SimulatedSubsystem("audio"),
        "voice": SimulatedSubsystem("voice"),
    }
    return subs
