#!/usr/bin/env python3
"""PoC C — seamless audiovisual transitions between character clips.

Extends the proven B2 architecture (VLC video-only + ffmpeg-predecoded
audio + PoC-A mixer + single ALSA output) to TWO clips played back to
back through a libVLC MediaListPlayer — the list player advances items
inside one vout, so the decoder/window chain survives the seam and no
black flash or desktop exposure occurs mid-sequence.

Transition sequencing (the core problem): B's dialogue must be
in-flight BEFORE B's video appears, or the pipeline latency (~250 ms
observed in B2) makes video run ahead of audio. Simply pausing B's
first frame (the B2 clip-start trick) would put a visible freeze at
the seam. Instead the sequencer EARLY-ARMS B's audio:

    arm B at  max( A_dialogue_finished,  T_A_end - lead_ms )

- A's dialogue PCM fully consumed guarantees zero dialogue overlap.
- T_A_end - lead_ms keeps B's PCM one pipeline-latency ahead of the
  video cut, so dialogue emerges exactly when B appears.
- Fallback: if B's video starts while A's audio is still trailing
  (item change before source-finish), B's video is paused and held
  until A finishes — bounded, logged, never unbounded.
- lead_ms defaults to av_sync_ms (the measured compensation), so the
  250 ms is accounted for at the transition rather than added on top.

Clip A still gets the standard B2 co-start (arm at Playing + optional
video-hold compensation); clip B normally needs NO pause because its
audio was pre-positioned. Both paths are instrumented.

Usage:
  av_trans_poc.py --video-a A.mp4 --video-b B.mp4 \
      --ambience amb.wav --sfx bells.wav [--av-sync-ms 250]
"""
import argparse, math, os, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mixer_poc as M
import av_pre_poc as P            # PredecodedSource, probes, pcm_holders


# ---------------------------------------------------------- sequencer
class TransSeq:
    """Pure transition-timing logic — drives the arm/hold decision.
    tick() is called ~every 10 ms with the current world state and
    returns action tokens the harness performs. Fully testable with
    a fake clock — no VLC or mixer objects involved.

    Inputs per tick:
      a_fin      outgoing dialogue source reached 'finished'
      item_idx   index of media currently on the internal player
      rem_a_ms   video-A remaining time (dur - position); None if
                 position unreadable
    Actions returned: 'arm_b', 'pause_b', 'resume_b'."""

    def __init__(self, lead_ms):
        self.lead = lead_ms
        self.b_armed = False
        self.holding = False          # video B paused waiting on A

    def tick(self, now, a_fin, item_idx, rem_a_ms):
        a = []
        if self.b_armed:
            return a
        if item_idx >= 1:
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
            # still on clip A: arm inside the lead window only after
            # A's dialogue has fully delivered
            if a_fin and (rem_a_ms is None or rem_a_ms <= self.lead):
                self.b_armed = True
                a.append("arm_b")
        return a


# ----------------------------------------------------------- harness
class AVTransHarness:
    def __init__(self, vlc_mod, master, device, av_sync_ms,
                 lead_ms, no_video=False):
        self.vlc = vlc_mod
        args = ["--no-video-title-show", "--quiet", "--no-audio"]
        if no_video:
            args.append("--no-video")
        elif os.environ.get("MM_FULLSCREEN", "1") != "0":
            args.append("--fullscreen")
        self.inst = vlc_mod.Instance(*args)
        self.mlp = self.inst.media_list_player_new()
        self.mp = self.mlp.get_media_player()
        self.mx = M.Mixer("alsa", device, master=master)
        self.av_sync_ms = av_sync_ms
        self.lead_ms = lead_ms if lead_ms is not None else av_sync_ms
        self.trans_log = []           # (label, monotonic) per cycle
        self.item_idx = -1
        self.amb = None               # ambience source ref
        self._mrls = []

    def _mk_source(self, path, vol):
        off = P.audio_start_offset(path)
        s = P.PredecodedSource(path, "character_media", vol,
                               start_offset_s=off)
        s.expected = P.audio_duration_frames(path)
        self.mx.sources[s.id] = s
        s.start()                     # decoder prebuffers (cap-bound)
        return s

    def _item_index(self):
        """Current item on the MLP's internal player (mrl compare)."""
        try:
            media = self.mp.get_media()
            if media is None:
                return -1
            mrl = media.get_mrl()
            for i, m in enumerate(self._mrls):
                if mrl.endswith(os.path.basename(m)):
                    return i
        except Exception:
            pass
        return -1

    def _video_pos_ms(self):
        t = self.mp.get_time()
        return t if t >= 0 else None  # -1 = ended/not-valid (spec)

    def play_pair(self, path_a, path_b, vol_a, vol_b, dur_a_ms):
        """One seamless A→B sequence. Returns transition timestamps."""
        log = {}
        src_a = self._mk_source(path_a, vol_a)
        src_b = self._mk_source(path_b, vol_b)
        self.ml = self.inst.media_list_new()
        self._mrls = []
        for p in (path_a, path_b):
            m = self.inst.media_new(p)
            self._mrls.append(m.get_mrl())
            self.ml.add_media(m)
        self.mlp.set_media_list(self.ml)
        seq = TransSeq(self.lead_ms)

        t0 = time.monotonic()
        self.mlp.play()
        log["t_play"] = t0
        # clip-A co-start (B2 semantics): arm at Playing + video hold
        deadline = t0 + 3.0
        while time.monotonic() < deadline:
            if self.mp.get_state() == self.vlc.State.Playing \
                    and self._item_index() == 0:
                break
            time.sleep(0.01)
        src_a.arm()
        log["t_a_arm"] = time.monotonic()
        log["a_arm_offset_ms"] = (log["t_a_arm"] - t0) * 1e3
        if self.av_sync_ms > 0:
            try:
                self.mp.set_pause(True)
                time.sleep(self.av_sync_ms / 1000.0)
                self.mp.set_pause(False)
            except Exception as e:
                M.note(f"clip-A av-sync pause failed: {e}")
        log["a_comp_ms"] = self.av_sync_ms

        # ---- transition sequencer loop -----------------------------
        item = 0
        amb_src = getattr(self, "amb", None)
        amb_frames_at_seam = None
        deadline = t0 + max(30.0, dur_a_ms / 1000.0 * 4 + 60)
        while time.monotonic() < deadline:
            item = self._item_index()
            pos = self._video_pos_ms()
            rem = (dur_a_ms - pos) if (item == 0
                                       and pos is not None) else None
            acts = seq.tick(time.monotonic(),
                            src_a.state == "finished",
                            item, rem)
            for act in acts:
                log[f"t_{act}"] = time.monotonic()
                if act == "arm_b":
                    src_b.arm()
                    print(f"  TRANS arm B "
                          f"(a_fin={src_a.state} item={item} "
                          f"rem_a={rem and int(rem)}ms)", flush=True)
                elif act == "pause_b":
                    self.mp.set_pause(True)
                    log["t_pause_b"] = time.monotonic()
                    print("  TRANS hold: video B paused (A audio "
                          "trailing)", flush=True)
                elif act == "resume_b":
                    self.mp.set_pause(False)
                    print("  TRANS hold released — video B resumed",
                          flush=True)
            if item >= 1 and "t_item_change" not in log:
                log["t_item_change"] = time.monotonic()
                log["prev_item"] = item
                amb_frames_at_seam = \
                    amb_src.frames if amb_src else None
                print(f"  TRANS item changed -> clip B "
                      f"(a_frames={src_a.frames}/"
                      f"{src_a.expected})", flush=True)
            if item >= 1 and "t_b_video" not in log and \
                    pos is not None:
                # first valid B position — video presenting
                log["t_b_video"] = time.monotonic()
            if src_b.state == "finished" or item < 0 and \
                    self.mp.get_state() in (
                    self.vlc.State.Ended, self.vlc.State.Stopped):
                break
            time.sleep(0.01)
        log["b_armed_early"] = seq.b_armed and not seq.holding
        log["held"] = "t_pause_b" in log
        # transition duration: video-A end (item change) → first
        # valid B position — the visual gap the seam introduced
        if "t_item_change" in log and "t_b_video" in log:
            log["seam_ms"] = (log["t_b_video"]
                              - log["t_item_change"]) * 1e3
        if "t_arm_b" in log and "t_b_video" in log:
            # residual: B audio armed before/after B video appeared
            log["b_arm_vs_video_ms"] = (log["t_b_video"]
                                        - log["t_arm_b"]) * 1e3
        log["amb_frames_at_seam"] = amb_frames_at_seam
        self.trans_log.append(log)
        return src_a, src_b, log

    def stop_pair(self):
        try:
            self.mlp.stop()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2.0:
                if self.mlp.get_state() in (
                        self.vlc.State.Stopped,
                        self.vlc.State.Ended):
                    break
                time.sleep(0.02)
        except Exception as e:
            M.note(f"mlp stop: {e}")

    def teardown(self):
        try:
            self.stop_pair()
        except Exception as e:
            M.note(f"teardown: {e}")


# ---------------------------------------------------------- scenario
def scenario(h, va, vb, amb, sfx, cycles, va_vol, vb_vol, amb_vol,
             sfx_vol):
    dur_a_ms = (P.audio_duration_frames(va) or 0) * 20 or 15000
    for c in range(cycles):
        print(f"\n=== trans cycle {c + 1}/{cycles} ===", flush=True)
        # 1-2. output already open (mixer running); ambience up first
        h.amb = h.mx.sources.get(
            h.mx.play(amb, "ambience", amb_vol,
                      loop=True, fade_in_ms=400))
        amb_id = h.amb.id
        time.sleep(0.8)
        # 3-5. A plays; sfx cue mid-A; B preloaded inside play_pair
        sa = sb = log = None

        def _pair():
            nonlocal sa, sb, log
            sa, sb, log = h.play_pair(va, vb, va_vol, vb_vol,
                                      dur_a_ms)
        t = threading.Thread(target=_pair, daemon=True)
        t.start()
        time.sleep(2.0)                # mid-A SFX cue
        b = h.mx.play(sfx, "sfx", sfx_vol)
        time.sleep(1.0)
        h.mx.set_vol(b, min(2.0, sfx_vol * 1.5))
        t.join(timeout=120)
        # ambience continuity across the seam
        if h.amb and log and log.get("amb_frames_at_seam") is not None:
            f0 = log["amb_frames_at_seam"]
            time.sleep(0.4)
            d = h.amb.frames - f0
            print(f"  ambience continuity: +{d} frames across "
                  f"seam ({'OK' if d > 0 else 'STALL'})", flush=True)
        # 9-10. fade ambience, stop video, leave mixer running
        h.mx.stop(amb_id)
        M.wait_end(h.mx, amb_id, 5)
        h.stop_pair()
        h.amb = None
        time.sleep(0.4)
    h.mx.finish()


# ---------------------------------------------------------- selftest
def selftest():
    """TransSeq state machine + early-arm/fallback — no hardware."""
    fails = []

    # case 1: normal — A dialogue ends inside lead window → early arm
    s = TransSeq(250)
    acts = []
    # t=0..99: A playing, not finished, rem 800ms → nothing
    for i in range(100):
        acts += s.tick(i * 10, False, 0, 800 - i * 5)
    if acts:
        fails.append(f"early arm before lead window: {acts}")
    # rem falls into lead (<=250) but A not finished → still nothing
    acts = s.tick(1000, False, 0, 200)
    if acts:
        fails.append("armed while A dialogue still playing")
    # A finishes inside lead window → arm_b, no pause
    acts = s.tick(1010, True, 0, 180)
    if acts != ["arm_b"]:
        fails.append(f"expected [arm_b], got {acts}")
    if s.tick(1020, True, 1, None):
        fails.append("re-armed after item change")

    # case 2: video ended while A audio trailing → hold, then
    # arm+resume on finish
    s = TransSeq(250)
    acts = s.tick(0, False, 1, None)
    if acts != ["pause_b"]:
        fails.append(f"expected [pause_b], got {acts}")
    if s.tick(50, False, 1, None) != []:
        fails.append("hold released early")
    acts = s.tick(100, True, 1, None)
    if acts != ["arm_b", "resume_b"]:
        fails.append(f"expected [arm_b,resume_b], got {acts}")

    # case 3: A audio ends way early → NO arm until lead window
    s = TransSeq(250)
    if s.tick(0, True, 0, 9000):
        fails.append("premature arm: 9s of video A remaining")
    if s.tick(100, True, 0, 200) != ["arm_b"]:
        fails.append("no arm at lead window after early finish")

    # case 4: item change with A already finished → immediate arm
    s = TransSeq(250)
    acts = s.tick(0, True, 1, None)
    if acts != ["arm_b"]:
        fails.append(f"expected [arm_b] on late finish, got {acts}")

    ok = not fails
    print(f"RESULT transselftest: {'PASS' if ok else 'FAIL'}"
          + ("" if ok else f"  ({'; '.join(fails)})"))
    sys.exit(0 if ok else 1)


# ------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video-a")
    ap.add_argument("--video-b")
    ap.add_argument("--ambience")
    ap.add_argument("--sfx")
    ap.add_argument("--device",
                    default="plughw:CARD=Device_1,DEV=0")
    ap.add_argument("--cycles", type=int, default=1)
    ap.add_argument("--master", type=float, default=0.4)
    ap.add_argument("--va-vol", type=float, default=1.0)
    ap.add_argument("--vb-vol", type=float, default=1.0)
    ap.add_argument("--amb-vol", type=float, default=0.5)
    ap.add_argument("--sfx-vol", type=float, default=1.0)
    ap.add_argument("--av-sync-ms", type=int, default=250,
                    help="clip-start video hold compensation (B2: 250)")
    ap.add_argument("--lead-ms", type=int, default=None,
                    help="transition early-arm lead; default=av-sync")
    ap.add_argument("--max-s", type=float, default=300)
    ap.add_argument("--transselftest", action="store_true")
    a = ap.parse_args()
    if a.transselftest:
        selftest()
    media = {"video-a": a.video_a, "video-b": a.video_b,
             "ambience": a.ambience or a.sfx, "sfx": a.sfx}
    for name, f in media.items():
        if not f or not os.path.isfile(f):
            print(f"missing media ({name}): {f}")
            sys.exit(2)
    import shutil
    for tool in ("ffmpeg", "ffprobe", "aplay"):
        if not shutil.which(tool):
            print(f"{tool} required")
            sys.exit(2)
    import vlc
    h = AVTransHarness(vlc, a.master, a.device,
                       a.av_sync_ms, a.lead_ms)
    # API surface needed by the transition path
    need = [("media_list_player_new", h.inst),
            ("media_list_new", h.inst), ("media_new", h.inst)]
    for meth, obj in need:
        if not hasattr(obj, meth):
            print(f"python-vlc missing {meth} — cannot run")
            sys.exit(2)
    if not hasattr(h.mlp, "get_media_player"):
        print("python-vlc missing MediaListPlayer.get_media_player")
        sys.exit(2)

    print(f"PoC-C transitions: {os.path.basename(a.video_a)} -> "
          f"{os.path.basename(a.video_b)} cycles={a.cycles} "
          f"comp={a.av_sync_ms}ms lead={h.lead_ms}ms "
          f"mix={M.mix_engine()}", flush=True)
    import signal
    def bye(*_):
        h.mx.running = False
        h.mx.quit_when_idle = True
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    scn = threading.Thread(
        target=scenario,
        args=(h, a.video_a, a.video_b, media["ambience"], a.sfx,
              a.cycles, a.va_vol, a.vb_vol, a.amb_vol, a.sfx_vol),
        daemon=True)
    scn.start()
    h.mx.run(a.max_s)
    scn.join(timeout=10)
    h.teardown()

    seen, s_all = set(), []
    for s in h.mx.history + list(h.mx.sources.values()):
        if s.id not in seen:
            seen.add(s.id)
            s_all.append(s)
    pre = [s for s in s_all
           if isinstance(s, P.PredecodedSource)]
    und = (M.stats["aplay_underruns"] + M.stats["src_underruns"])
    holders = P.pcm_holders()

    print("\n======== PoC-C STATS ========")
    print(f"mix engine   : {M.mix_engine()}")
    print(f"output_opens : {M.stats['output_opens']}  (must be 1)")
    print(f"writes       : {M.stats['writes']}  "
          f"bytes={M.stats['bytes']}")
    print(f"underruns    : sink={M.stats['aplay_underruns']} "
          f"src={M.stats['src_underruns']} "
          f"late={M.stats['late_writes']}")
    print(f"limiter      : {M.stats['limiter_events']} frames")
    print(f"errors       : {M.stats['errors'] or 'none'}")
    _pk = max(1, M.stats["out_peak"])
    print(f"output level : peak={M.stats['out_peak']} "
          f"({20 * math.log10(_pk / 32767.0):+.1f} dBFS)")
    print("---- transitions ----")
    for i, log in enumerate(h.trans_log):
        print(f"  cycle {i+1}: armA_off={log.get('a_arm_offset_ms', -1):.0f}ms "
              f"compA={log.get('a_comp_ms')}ms "
              f"seam={log.get('seam_ms', -1):.0f}ms "
              f"B_arm_vs_video={log.get('b_arm_vs_video_ms', -1):.0f}ms "
              f"early={log.get('b_armed_early')} "
              f"held={log.get('held')}")
    print("---- sources (deduped) ----")
    print(f"{'id':>3} {'bus':<16} {'state':<9} {'frames':>7} "
          f"{'nz':>6} {'undr':>4} {'pk_out':>6} {'dBFS':>7} note")
    for s in s_all:
        exp = getattr(s, "expected", None)
        fr = f"{s.frames}/{exp}" if exp else str(s.frames)
        db = 20 * math.log10(max(1, s.peak_out) / 32767.0)
        note = ""
        if getattr(s, "start_offset_s", None):
            note = f"off={s.start_offset_s:.3f}s"
        print(f"{s.id:>3} {s.bus:<16} {s.state:<9} {fr:>7} "
              f"{s.nz:>6} {s.underruns:>4} {s.peak_out:>6} "
              f"{db:>6.1f} {note}")
    print(f"pcm_holders at exit: {sorted(holders)}")
    ok = (M.stats["output_opens"] == 1 and not M.stats["errors"]
          and und == 0
          and all(s.state == "finished" for s in pre)
          and all(s.frames > 0 for s in pre)
          and len(h.trans_log) == a.cycles
          and len(holders) <= 1)
    print(f"RESULT av-trans-poc: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
