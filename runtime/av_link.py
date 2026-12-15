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
import threading
import time

from shared import constants as C

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- sequencer
class TransSeq:
    """PoC-C port (scripts/poc/av_trans_poc.py) — pure transition-timing
    logic generalized from the 0→1 boundary to boundary→boundary+1 for
    arbitrary queued lists. tick() is driven ~every 15 ms with the
    current world state and returns action tokens the caller performs.
    Fully testable with a fake clock — no VLC or mixer objects inside.

    Inputs per tick:
      a_fin      outgoing dialogue source reached 'finished'
      item_idx   index of media currently on the internal player
      rem_a_ms   outgoing video remaining time (dur - position);
                 None if position unreadable
    Actions returned: 'arm_b', 'pause_b', 'resume_b'."""

    def __init__(self, lead_ms, boundary=0):
        self.lead = lead_ms
        self.boundary = boundary      # item index whose end precedes B
        self.b_armed = False
        self.holding = False          # video B paused waiting on A

    def tick(self, now, a_fin, item_idx, rem_a_ms):
        a = []
        if self.b_armed:
            return a
        if item_idx > self.boundary:
            # video B is already up but audio not armed
            if a_fin:
                self.b_armed = True
                a.append("arm_b")
                if self.holding:
                    self.holding = False
                    a.append("resume_b")
            elif not self.holding:
                # A dialogue still trailing → freeze B's first frame
                # rather than overlap character audio
                self.holding = True
                a.append("pause_b")
        else:
            # still on the outgoing item: arm inside the lead window
            # only after A's dialogue has fully delivered
            if a_fin and (rem_a_ms is None or rem_a_ms <= self.lead):
                self.b_armed = True
                a.append("arm_b")
        return a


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
        self.armed_at = None          # mono stamp, gate released for playback
        self.released_at = None       # mono stamp, resource released
        self.release_reason = None
        self.last_tracks = None       # tracker.audio_tracks source
        # Queued-next attach (PoC C): the FOLLOWING list item's source
        # predecodes ahead of the seam; TransSeq early-arms it inside
        # the outgoing item's lead window.
        # Early-arm window at a queued item boundary; defaults to the
        # same calibrated compensation as clip starts.
        self._lead_explicit = acfg.get("transition_lead_ms")
        self.lead_ms = int(self._lead_explicit or self.av_sync_ms or 0)
        self._next = None             # {"inst","src","path","armed","t_arm"}
        self._outgoing = None         # {"inst","src"} — advanced-from
                                      # item, kept until natural finish
        self._seq_thread = None
        self._seq_stop = threading.Event()
        self._seq_pending = False     # TransSeq owns the current arm
        self.b_arm_advance_ms = None  # arm→item-change span (commissioning)

    # ------------------------------------------------------------ attach
    def _attach_one(self, path, media_type, asset_id, owner, loop=False,
                    suppress_detection=None, exec_id=None):
        """Shared attach internals — returns (inst, src, tracks).
        No state writes; callers own record-keeping."""
        if media_type == "image" or not path:
            return None, None, None
        has_audio = self._am.audio_stream_present(path)
        tracks = (None if has_audio is None else int(bool(has_audio)))
        if has_audio is False:
            return None, None, tracks   # genuinely no embedded stream
        off = self._am.audio_start_offset(path) or 0.0
        exp = self._am.audio_duration_frames(path)
        try:
            inst = self.engine.play(
                source=str(path), bus=C.AUDIO_BUS_MEDIA,
                asset_id=asset_id or os.path.basename(str(path)),
                duration_s=None, dialogue=True, owner=owner,
                loop=loop, armed=False, start_offset_s=off,
                expected_frames=exp, exec_id=exec_id, embedded=True,
                suppress_detection=suppress_detection)
        except Exception as e:
            self.attach_error = str(e)
            log.warning("av attach failed for %s: %s", path, e)
            return None, None, tracks
        log.info("av attach %s gen=%s offset=%.3fs expect=%sf",
                 os.path.basename(str(path)), self.gen, off, exp)
        return inst, inst.handle, tracks

    def attach(self, path, gen, media_type=None, asset_id=None,
               owner="media", loop=False, suppress_detection=None,
               exec_id=None):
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
        self.armed_at = None
        self.released_at = None
        self.release_reason = None
        self.comp_ms = 0
        self.last_tracks = None
        self.b_arm_advance_ms = None
        if media_type == "image" or not path:
            return None
        self._attach_t0 = time.monotonic()
        inst, src, tracks = self._attach_one(
            path, media_type, asset_id, owner, loop=loop,
            suppress_detection=suppress_detection, exec_id=exec_id)
        self.last_tracks = tracks
        self.inst, self.src = inst, src
        return inst

    # ------------------------------------------- queued transitions (C)
    def attach_next(self, path, media_type=None, asset_id=None,
                    boundary=None, loop=False, suppress_detection=None,
                    exec_id=None):
        """Predecode the FOLLOWING item's embedded audio while the
        outgoing item still plays; a TransSeq daemon early-arms it
        inside the lead window (or holds B's first frame when A's
        dialogue overruns the seam). `boundary` is the outgoing item's
        index — callers pass it because the backend's item counter is
        event-driven and may not have advanced yet."""
        self._release_next()
        if not path or media_type == "image":
            return
        inst, src, tracks = self._attach_one(
            path, media_type, asset_id, "media", loop=loop,
            suppress_detection=suppress_detection, exec_id=exec_id)
        self.last_tracks = tracks
        if inst is None:
            return
        if boundary is None:
            idx = getattr(self.backend, "item_index", None)
            boundary = max(0, idx()) if idx else 0
        self._next = {"inst": inst, "src": src, "path": path,
                      "armed": False, "t_arm": None}
        outgoing = self.src           # capture — survives promote_next
        self._seq_stop.clear()
        self._seq_thread = threading.Thread(
            target=self._seq_run,
            args=(self._next, TransSeq(self.lead_ms, boundary), outgoing),
            daemon=True, name="av-trans-seq")
        self._seq_thread.start()
        log.info("av attach_next %s (boundary=%d)",
                 os.path.basename(str(path)), boundary)

    def _src_finished(self, src):
        if src is None:
            return True
        # Simulated backends hand back opaque handles — only real
        # MixSource objects carry state; treat anything else as finished
        # so the sequencer still arms the follow item on time.
        if getattr(src, "state", "finished") == "finished":
            return True
        if getattr(src, "state", None) is None:
            return True
        mx = getattr(getattr(self.engine, "backend", None), "mixer", None)
        get = getattr(mx, "get", None)
        return get is not None and get(src.id) is None

    def _seq_run(self, rec, seq, outgoing_src):
        """TransSeq driver — ~15 ms ticks until the next item is armed.
        No native VLC calls: item index is event-counted, position is
        the event-fed tracker cache; pause/resume go through the
        backend's bounded executor ops. The outgoing source is CAPTURED
        at attach time — it must play out naturally (a held frame's
        dialogue tail is never truncated)."""
        deadline = time.monotonic() + 600.0
        while not rec["armed"] and not self._seq_stop.is_set() \
                and time.monotonic() < deadline:
            item_idx = getattr(self.backend, "item_index",
                               lambda: -1)()
            pos = dur = None
            tp = getattr(self.backend, "tracker_position", None)
            if tp:
                pos, dur = tp()
            rem = ((dur - pos) if item_idx == seq.boundary
                   and pos is not None and dur else None)
            a_fin = self._src_finished(outgoing_src)
            try:
                acts = seq.tick(time.monotonic(), a_fin, item_idx, rem)
            except Exception:
                acts = []
            for act in acts:
                t = time.monotonic()
                if act == "arm_b":
                    arm = getattr(rec["src"], "arm", None)
                    if arm:
                        arm()
                    rec["armed"] = True
                    rec["t_arm"] = t
                    if self.src is rec["src"]:
                        self.armed = True
                        self._seq_pending = False
                    log.info("TRANS arm B (a_fin=%s item=%d rem=%s)",
                             a_fin, item_idx,
                             None if rem is None else int(rem))
                elif act == "pause_b":
                    log.info("TRANS hold: video B paused "
                             "(A audio trailing)")
                    sp = getattr(self.backend, "set_paused", None)
                    if sp:
                        sp(True)
                elif act == "resume_b":
                    log.info("TRANS hold released — video B resumed")
                    sp = getattr(self.backend, "set_paused", None)
                    if sp:
                        sp(False)
            time.sleep(0.015)
        if not rec["armed"] and not self._seq_stop.is_set():
            # Bounded: the deadline passed or the queue vanished — never
            # leave B frozen on its first frame.
            arm = getattr(rec["src"], "arm", None)
            if arm:
                arm()
            rec["armed"] = True
            rec["t_arm"] = time.monotonic()
            if seq.holding:
                sp = getattr(self.backend, "set_paused", None)
                if sp:
                    sp(False)
            if self.src is rec["src"]:
                self.armed = True
                self._seq_pending = False
            log.warning("TransSeq exited without arming — B armed late "
                        "(a_fin never observed)")

    def promote_next(self):
        """An in-list item advance completed (next_item event): the
        queued attach becomes the active one. The OUTGOING inst is kept
        alive — its PCM tail finishes naturally through the mixer
        (no discarded dialogue) until release()/the next attach."""
        nxt = self._next
        if nxt is None:
            return
        self._next = None
        if self.inst is not None:
            prev_out = self._outgoing
            if prev_out is not None:
                # Chained promotes (3+ item list): the displaced
                # outgoing tail is fully released — it would otherwise
                # linger until natural EOF pops it.
                try:
                    self.engine.stop(inst_id=prev_out["inst"].id)
                except Exception:
                    pass
            self._outgoing = {"inst": self.inst, "src": self.src}
        self.inst = nxt["inst"]
        self.src = nxt["src"]
        self.armed = nxt["armed"]
        self.comp_ms = 0
        self._seq_pending = not nxt["armed"]
        if nxt.get("t_arm") is not None:
            self.b_arm_advance_ms = (time.monotonic()
                                     - nxt["t_arm"]) * 1e3
        self.last_tracks = None

    def set_av_sync_ms(self, ms):
        """Live calibration (Audio Lab): updates the compensation used
        by every subsequent arm — persists via config.audio on save."""
        self.av_sync_ms = max(0, int(ms))
        self.lead_ms = int(self._lead_explicit or self.av_sync_ms)
        return self.av_sync_ms

    # ------------------------------------------------------------- events
    def on_playing(self):
        """Player reports Playing for the active generation — release
        the PCM gate, then apply the calibrated video hold. When a
        TransSeq owns this item's arm (queued transition), it decides
        arm timing — B2 arm-on-playing would overlap A's dialogue.
        libVLC re-emits Playing on resume-from-pause; that path
        ungates the source without re-arming or re-holding."""
        if self.src is None:
            return
        if self.armed:
            self._resume_inst()
            return
        if self._seq_pending:
            return
        # inst.handle is a MixSource on the mixer backend; simulated
        # backends return opaque handles — nothing to gate there.
        arm = getattr(self.src, "arm", None)
        if arm:
            arm()
        self.armed = True
        self.armed_at = time.monotonic()
        self.arm_offset_ms = ((self.armed_at - self._attach_t0)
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

    def on_pause(self):
        """OPERATOR pause — gate the source so buffered dialogue is
        held, not emitted or discarded, while video is frozen. The
        engine/backend pause preserves the MixSource deque — resume
        continues from the same logical position, no AV drift
        (comp-hold/end-hold pauses are filtered before this runs —
        those are compensation pauses where audio MUST keep flowing)."""
        if self.inst is None:
            return
        try:
            self.engine.pause(inst_id=self.inst.id)
        except Exception:
            pass

    def _resume_inst(self):
        if self.inst is None:
            return
        try:
            self.engine.resume(inst_id=self.inst.id)
        except Exception:
            pass

    # ------------------------------------------------------------ release
    def _release_next(self):
        self._seq_stop.set()
        nxt, self._next = self._next, None
        if nxt is None:
            return
        try:
            self.engine.stop(inst_id=nxt["inst"].id)
        except Exception:
            pass

    def release(self, reason="ended"):
        self._release_next()
        out, self._outgoing = self._outgoing, None
        if out is not None:
            try:
                self.engine.stop(inst_id=out["inst"].id)
            except Exception:
                pass
        inst, self.inst = self.inst, None
        self.src = None
        self.armed = False
        self._seq_pending = False
        # release anchor — attach/arm/release spans are the gate
        # evidence for the long-uptime AV-sync investigation
        self.released_at = time.monotonic()
        self.release_reason = reason
        if inst is None:
            return
        try:
            self.engine.stop(inst_id=inst.id)
        except Exception:
            pass
        log.info("av release gen=%s inst=%s (%s)",
                 self.gen, inst.id, reason)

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
            "next_attached": self._next is not None,
            "next_armed": bool(self._next and self._next["armed"]),
            "b_arm_advance_ms": (None if self.b_arm_advance_ms is None
                                 else round(self.b_arm_advance_ms, 1)),
            "released_at_mono": self.released_at,
            "release_reason": self.release_reason,
            "armed_at_mono": self.armed_at,
            # attach→release spans the whole clip (attach at play(),
            # release at end-of-resource) — it is a lifecycle span,
            # NOT attach→audio-start; audio-start latency is
            # arm_offset_ms (attach→arm), not this field
            "attach_to_release_ms": (
                None if self._attach_t0 is None or
                self.released_at is None else
                round((self.released_at - self._attach_t0) * 1e3, 1)),
            "arm_to_release_ms": (
                None if self.armed_at is None or
                self.released_at is None else
                round((self.released_at - self.armed_at) * 1e3, 1)),
            "attach_at_mono": self._attach_t0,
            "lead_ms": self.lead_ms,
            "frames": getattr(self.src, "frames", None),
            "expected_frames": getattr(
                self.src, "expected_frames", None),
        }
