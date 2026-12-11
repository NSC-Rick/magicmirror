"""AV link — pairs a video-only content player with its predecoded
embedded-audio source on the unified mixer (production port of PoC B2).

Physical evidence behind this design: concurrent libVLC audio is
silent on the commissioned hardware, and libVLC amem PCM callbacks
deliver at decode speed (29.4% dialogue loss, -270/+980 ms resyncs).
Prerecorded media needs neither — ffmpeg predecodes the embedded
stream into a normal MixSource and the VIDEO-ONLY player carries the
frames. Audio and video begin together via the armed gate.

Semantics (proven):
  attach(path)     — at play time: ffprobe the embedded stream,
                     create an armed=False MixSource through
                     engine.play() so it is a first-class bus citizen
                     (gain/fades/ducking all apply — single volume
                     authority). Decoder prebuffers while the player
                     arms its vout.
  on_playing()     — the player reports Playing → src.arm() releases
                     PCM, then av_sync_ms>0 holds the video that long
                     so pipeline latency is absorbed without dropping
                     samples (video-ahead compensation, calibrated
                     250 ms on this Pi — config, not a universal
                     constant).
  release()        — end/stop/error/new play → the inst is stopped;
                     an unarmed source (video never started) is still
                     released cleanly.
  Sync truth       — expected frames (ffprobe duration) vs delivered
                     frames land in the mixer snapshot; the 0-frame
                     underfill IS the silent-clip detector.
"""
import logging
import os
import time

from shared import constants as C

log = logging.getLogger(__name__)


class AvLink:
    """Attach/arm/release bookkeeping between MediaEngine and
    AudioEngine. One attach per play generation — a new play replaces
    the previous attach."""

    def __init__(self, audio_engine, media_backend, acfg=None):
        from . import audio_mixer
        self._am = audio_mixer
        self.engine = audio_engine
        self.backend = media_backend
        acfg = acfg or {}
        # Positive: hold video this long after Playing while audio
        # flows (video-ahead compensation). Negative: early-arm —
        # event-driven arming cannot precede the Playing event, so
        # negative values clamp to 0 with a note.
        self.av_sync_ms = int(acfg.get("av_sync_ms", 0) or 0)
        if self.av_sync_ms < 0:
            log.info("av_sync_ms=%d unsupported in event-driven "
                     "arming — clamped to 0", self.av_sync_ms)
            self.av_sync_ms = 0
        self.gen = None               # active play generation
        self.inst = None              # AudioInstance on character_media
        self.src = None               # MixSource
        self.armed = False
        self.arm_offset_ms = None     # play→arm span (commissioning)
        self.comp_ms = 0              # hold actually applied
        self.attach_error = None
        self._attach_t0 = None
        self.last_tracks = None       # tracker.audio_tracks source

    # ------------------------------------------------------------ attach
    def attach(self, path, gen, media_type=None, asset_id=None,
               owner="media"):
        """Predecode the embedded audio of `path` as a gated
        character_media instance. Called at play() so the decoder
        prebuffers while the player's vout arms. No-audio clips and
        non-video media attach nothing."""
        self.release(reason="superseded")
        self.gen = gen
        self.inst = self.src = None
        self.armed = False
        self.attach_error = None
        self.arm_offset_ms = None
        self.comp_ms = 0
        self.last_tracks = None
        if media_type == "image" or not path:
            return None
        has_audio = self._am.audio_stream_present(path)
        self.last_tracks = (None if has_audio is None
                            else int(bool(has_audio)))
        if has_audio is False:
            return None               # genuinely no embedded stream
        off = (self._am.audio_start_offset(path)
               if has_audio is not False else 0.0)
        exp = (self._am.audio_duration_frames(path)
               if has_audio is not False else None)
        self._attach_t0 = time.monotonic()
        try:
            inst = self.engine.play(
                source=str(path), bus=C.AUDIO_BUS_MEDIA,
                asset_id=asset_id or os.path.basename(str(path)),
                duration_s=None, dialogue=True, owner=owner,
                armed=False, start_offset_s=off,
                expected_frames=exp)
        except Exception as e:
            # An audio-attach failure must not kill the video — play
            # proceeds silently and the error is reported (honest
            # degradation, never a hang).
            self.attach_error = str(e)
            log.warning("av attach failed for %s: %s", path, e)
            return None
        self.inst = inst
        self.src = inst.handle
        log.info("av attach %s gen=%s offset=%.3fs expect=%sf",
                 os.path.basename(str(path)), gen, off, exp)
        return inst

    # ------------------------------------------------------------- events
    def on_playing(self):
        """Player reports Playing for the active generation — release
        the PCM gate, then apply the calibrated video hold."""
        if self.src is None or self.armed:
            return
        # inst.handle is a MixSource on the mixer backend; simulated
        # backends return opaque handles — nothing to gate there.
        arm = getattr(self.src, "arm", None)
        if arm:
            arm()
        self.armed = True
        self.arm_offset_ms = ((time.monotonic() - self._attach_t0)
                              * 1e3 if self._attach_t0 else None)
        self.comp_ms = self.av_sync_ms
        if self.av_sync_ms > 0:
            hold = getattr(self.backend, "hold_start", None)
            if hold:
                try:
                    hold(self.av_sync_ms)
                except Exception as e:
                    log.warning("av-sync hold failed: %s", e)
        log.info("av arm gen=%s offset=%sms comp=%dms", self.gen,
                 self.arm_offset_ms, self.comp_ms)

    # ------------------------------------------------------------ release
    def release(self, reason="ended"):
        inst, self.inst = self.inst, None
        self.src = None
        self.armed = False
        if inst is None:
            return
        try:
            self.engine.stop(inst_id=inst.id)
        except Exception:
            pass
        log.debug("av release gen=%s (%s)", self.gen, reason)

    # ------------------------------------------------------------- info
    def snapshot(self):
        """Instrumentation for health/diagnostics — the same numbers
        the PoC acceptance matrix measured."""
        return {
            "generation": self.gen,
            "attached": self.inst is not None,
            "armed": self.armed,
            "arm_offset_ms": (None if self.arm_offset_ms is None else
                              round(self.arm_offset_ms, 1)),
            "comp_ms": self.comp_ms,
            "av_sync_ms": self.av_sync_ms,
            "attach_error": self.attach_error,
            "inst_id": self.inst.id if self.inst else None,
            "audio_tracks": self.last_tracks,
            "frames": getattr(self.src, "frames", None),
            "expected_frames": getattr(
                self.src, "expected_frames", None),
        }
