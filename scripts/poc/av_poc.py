#!/usr/bin/env python3
"""PoC B — synchronized audiovisual playback through the PoC-A mixer.

libVLC plays the VIDEO (vout intact — fullscreen window on the Pi's
display) while its DECODED AUDIO is delivered to the unified mixer via
audio_set_callbacks (the amem module — no --aout flag, so the player
can NEVER open a device). The mixer remains the single PCM client;
bells/dialogue are independent mixer sources exactly as in PoC A.

Clock ownership: libVLC keeps the master A/V clock and paces play_cb
delivery at presentation time. We bound mixer-side latency:
 - VLCSource queue flushed-to-newest on overflow (never block the
   VLC callback thread — that IS the native-deadlock vector).
 - aplay --buffer-time caps the ALSA ring (output latency).
 - optional --av-delay-ms → mp.audio_set_delay() compensation.
Instrumentation reports pts arrival lag, media-time vs delivered-
audio position (drift), and device ownership — not just "looked OK".

Usage:
  av_poc.py --video santa.mp4 --sfx bells.mp3 --cycles 1
"""
import argparse, ctypes, os, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mixer_poc as M

FRAME_B = M.FRAME_BYTES
PCMDEV = "/dev/snd/pcmC3D0p"          # assert-only target

# libvlc ctypes callback types — kept alive on the harness object.
PlayCb   = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p,
                            ctypes.c_uint, ctypes.c_int64)
PauseCb  = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int64)
ResumeCb = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int64)
FlushCb  = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int64)
DrainCb  = ctypes.CFUNCTYPE(None, ctypes.c_void_p)

# ------------------------------------------------------------ alsa sink
_APLAY_BUFFER_US = os.environ.get("MM_APLAY_BUFFER_US", "150000")
_orig_open = M.open_output

def _av_open(backend, device, fake=False):
    """ALSA sink with a bounded ring so output latency is known.
    Other backends (fake/pipewire) pass through to the validated
    PoC-A implementation unchanged."""
    if backend == "alsa" and not fake:
        import subprocess
        cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE",
               "-r", str(M.RATE), "-c", str(M.CH),
               f"--buffer-time={_APLAY_BUFFER_US}"]
        if device:
            cmd += ["-D", device]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        M.stats["output_opens"] += 1
        print(f"  output OPEN [alsa buffer={_APLAY_BUFFER_US}us] "
              f"{' '.join(cmd)}", flush=True)
        return p
    return _orig_open(backend, device, fake=fake)

M.open_output = _av_open

def pcm_holders():
    """Processes holding the PCM device — must be exactly ONE
    (our aplay child) the whole run."""
    holders = set()
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    try:
                        if os.readlink(f"/proc/{pid}/fd/{fd}") \
                                .startswith("/dev/snd/pcm"):
                            holders.add(pid)
                    except OSError:
                        pass
            except OSError:
                pass
    except OSError:
        pass
    return holders

# ------------------------------------------------------------- source
class VLCSource(M.Source):
    """Mixer source fed by libVLC audio_set_callbacks (amem).

    CRITICAL (physical finding): libVLC delivers decoded PCM at
    DECODE speed, NOT at presentation time — callbacks arrive early
    (4.19 s of pts in 3 s wall on the smoketest). A fixed-cap FIFO
    therefore overflows with FUTURE audio; discarding it is what
    destroyed the dialogue. This source is instead a PTS-SCHEDULED
    queue: every 20 ms frame is tagged with its pts and released
    only when its presentation time arrives against the wall clock
    anchored at first_pts (±monitor resync). Bursts are absorbed by
    a 1.2 s queue; overflow drops only the OLDEST frame (never a
    wholesale flush) with exact accounting.

    take() states: bytes=deliver | "fill"=scheduled silence (frame
    not yet due / priming / paused) | "empty"=a frame is OVERDUE
    but undelivered (genuine starvation) | None=EOF drained.
    `self.clock` is injectable for deterministic tests."""

    LEAD_S = 0.02                          # release lead-time margin

    def __init__(self, bus, vol):
        import collections as _c
        M.Source._id += 1
        self.id = M.Source._id
        self.path, self.bus, self.vol = "<vlc>", bus, vol
        self.loop = False
        self.state = "playing"
        self.fade_in_ms = self.fade_out_ms = 0
        self.t0 = None                     # wall anchor at first_pts
        self.stop_at = None
        self.buf = _c.deque()              # (pts_us, frame_bytes)
        self.cap = 60                      # ~1.2 s of early delivery
        self.min_fill = 3
        self.primed = False
        self.done = threading.Event()
        self.eof = False
        self.dec_err = None
        self.proc = None
        self.thread = None                 # no decoder thread
        self.clock = time.monotonic        # injectable
        self._pend = bytearray()
        self._pend_pts = None              # pts of next unframed byte
        # ---- complete PCM accounting ----
        self.rx_bytes = 0                  # bytes received from vlc
        self.enqueued = 0                  # frames queued
        self.dropped = 0                   # frames discarded (overflow)
        self.delivered = 0                 # frames released to mixer
        self.overflows = 0                 # overflow EVENTS
        self.cb_frames = 0
        self.first_pts = None
        self.last_pts = None
        self.last_del_pts = None           # pts of last released frame
        self.pts_valid = True              # False if pts never moves
        self._pts_stall = 0
        self.bytes_per_unit = M.CH * M.SW  # auto-calibrated
        self.lag_min = self.lag_max = 0.0
        # diagnostics shared with Source
        self.frames = self.nz = 0
        self.peak_in = self.peak_out = self.recent_peak = 0
        self.rss = 0.0
        self.underruns = self.fills = 0

    # ---- ingestion (VLC callback thread — NEVER block) ----
    def on_samples(self, data, pts):
        if self.done.is_set():
            return
        self.cb_frames += 1
        self.rx_bytes += len(data)
        now = self.clock()
        if self.first_pts is None:
            self.first_pts = pts
            self.t0 = now
            self._pend_pts = pts
        else:
            lag = ((pts - self.first_pts) / 1e6) - (now - self.t0)
            self.lag_min = min(self.lag_min, lag)
            self.lag_max = max(self.lag_max, lag)
            if pts == self.last_pts:
                self._pts_stall += 1
                if self._pts_stall >= 3 and self.pts_valid:
                    self.pts_valid = False
                    M.note(f"src#{self.id}: pts stalled — "
                           "falling back to FIFO release")
            else:
                self._calibrate(pts)
        self.last_pts = pts
        if self._pend_pts is None:
            self._pend_pts = pts
        self._pend += data
        while len(self._pend) >= FRAME_B:
            frag = bytes(self._pend[:FRAME_B])
            del self._pend[:FRAME_B]
            fp = self._pend_pts
            self._pend_pts += int(FRAME_B / (M.CH * M.SW)
                                  / M.RATE * 1e6)
            if len(self.buf) >= self.cap:
                self.buf.popleft()      # drop OLDEST only — keep the
                self.dropped += 1       # newest valid audio
                self.overflows += 1
            self.buf.append((fp, frag))
            self.enqueued += 1

    def _calibrate(self, pts):
        """Infer bytes-per-'count'-unit vs pts granularity once, on
        the second distinct callback: pts_delta(µs) should equal
        count * bytes_per_unit / (rate*ch*sw) * 1e6."""
        if self._cal_done or self.last_pts is None:
            return
        self._cal_done = True
        delta_us = pts - self.last_pts
        if delta_us <= 0:
            return
        last_cb_bytes = self.rx_bytes
        # can't recover exact count; log the implied rate for review
        print(f"  src#{self.id}: pts delta={delta_us}us across last "
              f"callback ({last_cb_bytes}B cumulative)", flush=True)

    _cal_done = False

    # ---- scheduled release ----
    def _due(self, pts):
        if not self.pts_valid or self.t0 is None:
            return True
        return self.clock() >= \
            self.t0 + (pts - self.first_pts) / 1e6 - self.LEAD_S

    def resync(self, delta_s):
        """Monitor-driven clock correction: shift the wall anchor so
        delivered audio tracks mp.get_time() (bounded ±500 ms)."""
        if self.t0 is not None:
            self.t0 += max(-0.5, min(0.5, delta_s))

    def take(self):
        if self.state == "paused":
            return "fill"
        if self.buf:
            pts, frag = self.buf[0]
            if self._due(pts):
                self.buf.popleft()
                self.delivered += 1
                self.last_del_pts = pts
                return frag
            return "fill"               # not yet due — silence
        if self.eof or self.done.is_set():
            return None                 # drained
        # empty queue: underrun only if the NEXT expected frame is
        # already overdue; otherwise it's scheduled silence.
        if self.first_pts is None:
            return "fill"
        nxt = (self.last_del_pts + 20000) if self.last_del_pts \
            is not None else self.first_pts
        if self._due(nxt):
            return "empty"
        return "fill"

    def on_end(self):
        self.eof = True

    def on_flush(self):
        self.buf.clear()
        self._pend.clear()
        self._pend_pts = None
        self.first_pts = None
        self.t0 = None

    def on_pause(self):
        self.state = "paused"
        self._paused_at = self.clock()

    def on_resume(self):
        if self.state == "paused":
            self.state = "playing"
            # shift anchor by the pause duration — pts continuity
            if self.t0 is not None:
                self.t0 += self.clock() - self._paused_at

    def start(self):
        pass                            # lifecycle driven by player

    def accounting(self):
        """Every byte must be explainable."""
        pending_frames = len(self.buf)
        return {
            "rx_bytes": self.rx_bytes,
            "rx_frames": self.rx_bytes // FRAME_B,
            "enqueued": self.enqueued,
            "delivered": self.delivered,
            "queued": pending_frames,
            "dropped": self.dropped,
            "pend_bytes": len(self._pend),
            "balanced": self.enqueued ==
                self.delivered + self.dropped + pending_frames,
        }

# ------------------------------------------------------------- harness
class AVHarness:
    def __init__(self, vlc_mod, video, sfx, master,
                 device="plughw:CARD=Device_1,DEV=0",
                 no_video=False):
        self.vlc = vlc_mod
        self.video, self.sfx = video, sfx
        args = ["--no-video-title-show", "--quiet"]
        if no_video:
            args.append("--no-video")
        elif os.environ.get("MM_FULLSCREEN", "1") != "0":
            args.append("--fullscreen")
        self.inst = vlc_mod.Instance(*args)
        self.player = self.inst.media_player_new()
        self.mx = M.Mixer("alsa",
                          device or os.environ.get(
                              "MM_AUDIO_DEVICE",
                              "plughw:CARD=Device_1,DEV=0"),
                          master=master)
        self.active = None
        self._cbs = []
        self._wire_callbacks()

    # --- vlc audio callbacks ---
    def _wire_callbacks(self):
        def play(opaque, samples, count, pts):
            try:
                n = int(count) * M.CH * M.SW     # s16 stereo frames
                data = ctypes.string_at(samples, n)
                if self.active is not None:
                    self.active.on_samples(data, pts)
            except Exception as e:
                M.note(f"play_cb: {e}")
        def pause(opaque, pts):
            if self.active is not None:
                self.active.on_pause()
        def resume(opaque, pts):
            if self.active is not None:
                self.active.on_resume()
        def flush(opaque, pts):
            if self.active is not None:
                self.active.on_flush()
        def drain(opaque):
            if self.active is not None:
                t0 = time.monotonic()
                while self.active.buf and \
                        time.monotonic() - t0 < 0.5:
                    time.sleep(0.005)
        self._cbs = [PlayCb(play), PauseCb(pause), ResumeCb(resume),
                     FlushCb(flush), DrainCb(drain)]
        # libvlc_audio_set_callbacks(mp, play, pause, resume, flush,
        #                            drain, opaque) — opaque is the
        # 6th arg; None → callbacks get NULL context (unused).
        self.player.audio_set_callbacks(*self._cbs, None)
        self.player.audio_set_format("S16N", M.RATE, M.CH)
        em = self.player.event_manager()
        em.event_attach(self.vlc.EventType.MediaPlayerEndReached,
                        lambda *_: self._end())
        em.event_attach(self.vlc.EventType.MediaPlayerEncounteredError,
                        lambda *_: M.note("vlc player error"))

    def _end(self):
        if self.active is not None:
            self.active.on_end()

    def play_clip(self, path, vol=1.0):
        """Hand a NEW mixer source the decoded PCM of `path` and start
        the player — video visible, audio through the mixer."""
        s = VLCSource("character_media", vol)
        self.mx.sources[s.id] = s
        self.active = s
        media = self.inst.media_new(path)
        self.player.set_media(media)
        self.player.play()
        print(f"  src#{s.id} START character_media "
              f"{os.path.basename(path)} (vlc→mixer)", flush=True)
        return s.id

    def monitor(self, dur_s):
        """Periodic A/V sync truth: media position vs delivered audio
        (by PTS), queue occupancy in ms, pts arrival lag, resyncs,
        pcm device ownership."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < dur_s:
            s = self.active
            if s is None:
                break
            mt = self.player.get_time()      # ms, video clock
            delivered_ms = ((s.last_del_pts - s.first_pts) / 1e3
                            if s.last_del_pts is not None
                            and s.first_pts is not None else 0)
            drift = mt - delivered_ms
            # bounded clock correction toward the video clock
            if abs(drift) > 250 and s.t0 is not None:
                s.resync(-drift / 1e3)
                print(f"  resync: drift {drift:+.0f}ms corrected",
                      flush=True)
            q_ms = (s.buf[-1][0] - s.buf[0][0]) / 1e3 \
                if len(s.buf) > 1 else 0
            state = self.player.get_state()
            holders = pcm_holders()
            print(f"  sync t={mt}ms audio_pts={delivered_ms:.0f}ms "
                  f"Δ={drift:.0f}ms q={len(s.buf)}({q_ms:.0f}ms) "
                  f"ofl={s.overflows}/drop={s.dropped} "
                  f"lag[{s.lag_min * 1e3:+.0f},"
                  f"{s.lag_max * 1e3:+.0f}]ms "
                  f"state={state} pcm={sorted(holders)}", flush=True)
            time.sleep(1.0)

    def stop_clip(self):
        try:
            self.player.stop()
        except Exception:
            pass

    def teardown(self):
        """Unregister callbacks + stop — clean VLC lifecycle exit."""
        try:
            self.player.stop()
        except Exception:
            pass
        try:
            self.player.audio_set_callbacks(
                None, None, None, None, None, None)
        except Exception:
            pass

# ------------------------------------------------------------- scenario
def scenario(h, video, sfx, cycles):
    for c in range(cycles):
        print(f"\n=== av cycle {c + 1}/{cycles} ===", flush=True)
        sid = h.play_clip(video)
        s = h.mx.sources[sid]
        threading.Thread(target=h.monitor, args=(12,), daemon=True
                         ).start()
        time.sleep(1.5)
        b = h.mx.play(sfx, "sfx", 0.65)
        time.sleep(1.0)
        h.mx.set_vol(b, 0.90)
        time.sleep(0.8)
        h.mx.duck("sfx", 0.80, hold_s=1.2)
        time.sleep(1.5)
        if not M.wait_end(h.mx, b, 8):
            h.mx.stop(b)
            M.wait_end(h.mx, b, 2)
        M.wait_end(h.mx, sid, 60)           # video completes naturally
        time.sleep(0.5)
    h.mx.finish()

def avselftest():
    """Deterministic VLCSource regression — fake clock, no hardware,
    no libvlc needed. Simulates bursty/early/irregular delivery and
    requires COMPLETE PCM accounting + zero unintended loss."""
    fails = []
    F = FRAME_B

    def mk():
        s = VLCSource("character_media", 1.0)
        clk = [100.0]                       # fake monotonic
        s.clock = lambda: clk[0]
        return s, clk

    # -- 1. bursty early delivery: 20 frames in ONE cb, pts=0 -------
    s, clk = mk()
    s.on_samples(bytes(F * 20), pts=0)
    n_rel = 0
    for i in range(60):                    # 1.2 s of ticks
        t = s.take()
        if isinstance(t, bytes):
            n_rel += 1
        clk[0] += 0.02
    if n_rel != 20:
        fails.append(f"bursty: delivered {n_rel}/20")
    if s.dropped:
        fails.append(f"bursty: dropped {s.dropped}")

    # -- 2. frames must NOT release before their pts --------------
    s, clk = mk()
    s.on_samples(bytes(F * 2), pts=0)            # anchor burst
    s.on_samples(bytes(F * 5), pts=500000)       # +500 ms future
    s.take(); s.take()                           # anchor frames due now
    got = [s.take() for _ in range(4)]           # 80 ms of ticks
    if any(isinstance(t, bytes) for t in got):
        fails.append("released audio before pts")
    clk[0] += 0.5                                # reach +500 ms pts
    if not isinstance(s.take(), bytes):
        fails.append("audio not released at pts")

    # -- 3. variable counts + partial blocks -----------------------
    s, clk = mk()
    chunks = [F // 3, F * 2, F - 10, 10, F * 3]   # = 5.97 frames
    for i, c in enumerate(chunks):
        s.on_samples(bytes(c), pts=i * 15000)
    rx_f = s.rx_bytes // F
    got = 0
    for _ in range(50):
        if isinstance(s.take(), bytes):
            got += 1
        clk[0] += 0.02
    if got != rx_f or s.enqueued != got + s.dropped + len(s.buf):
        fails.append(
            f"partial/var: got={got} expect={rx_f} "
            f"acct={s.accounting()}")

    # -- 4. EOF drains the whole queue -----------------------------
    s, clk = mk()
    s.on_samples(bytes(F * 4), pts=0)
    s.on_end()
    got = 0
    while True:
        t = s.take()
        if t is None:
            break
        if isinstance(t, bytes):
            got += 1
        clk[0] += 0.02
    if got != 4:
        fails.append(f"eof drain: {got}/4")

    # -- 5. pause / flush / resume ----------------------------------
    s, clk = mk()
    s.on_samples(bytes(F * 3), pts=0)
    s.take()                                   # 1 released
    s.on_pause()
    if s.take() != "fill":
        fails.append("pause should emit silence")
    s.on_resume()                              # anchor shifted by pause
    s.on_flush()
    if s.buf or s._pend:
        fails.append("flush didn't clear queue")
    s.on_samples(bytes(F * 2), pts=5000)              # fresh pts re-anchor
    if not isinstance(s.take(), bytes):
        fails.append("post-flush audio not released")

    # -- 6. pts stalled → FIFO fallback -----------------------------
    s, clk = mk()
    for _ in range(4):
        s.on_samples(bytes(F), pts=0)                 # pts never advances
    if s.pts_valid:
        fails.append("stalled pts not detected")
    if not isinstance(s.take(), bytes):
        fails.append("fifo fallback didn't deliver")

    # -- 7. overflow drops ONLY oldest, never wholesale -------------
    s, clk = mk()
    s.cap = 4
    s.on_samples(bytes(F * 10), pts=0)
    if len(s.buf) != 4 or s.dropped != 6 or s.enqueued != 10:
        fails.append(f"overflow: buf={len(s.buf)} "
                     f"dropped={s.dropped} enq={s.enqueued}")
    acct = s.accounting()
    if not acct["balanced"]:
        fails.append(f"accounting unbalanced: {acct}")

    # -- 8. overdue-empty is a real underrun ------------------------
    s, clk = mk()
    s.on_samples(bytes(F * 2), pts=0)
    s.take(); s.take()                         # drain both
    clk[0] += 0.1                              # next frame overdue
    if s.take() != "empty":
        fails.append("overdue frame not flagged underrun")
    if s.take() != "empty":
        fails.append("persistent starvation not flagged")

    ok = not fails
    print(f"RESULT avselftest: {'PASS' if ok else 'FAIL'}"
          + ("" if ok else f"  ({'; '.join(fails)})"))
    sys.exit(0 if ok else 1)


def smoketest(media):
    """Init the REAL python-vlc binding path — instance, player,
    audio_set_callbacks + audio_set_format — then 3s of decoded-
    callback capture with --no-video. Verifies what commissioning
    actually needs before any mixer/output work."""
    import vlc
    fails = []
    try:
        h = AVHarness(vlc, media, media, 0.5, no_video=True)
    except Exception as e:
        print(f"SMOKETEST FAIL: AVHarness init: {e}")
        sys.exit(1)
    print("  harness init OK — callbacks + format registered")
    sid = h.play_clip(media)
    s = h.mx.sources[sid]
    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.0:
        time.sleep(0.25)
    cb = s.cb_frames
    delivered = s.cb_frames and len(s.buf) + s.frames
    state = h.player.get_state()
    print(f"  3s capture: cb_frames={cb} buffered={len(s.buf)} "
          f"pts_range=[{s.first_pts}..{s.last_pts}] state={state}")
    if cb == 0:
        fails.append("zero audio callbacks — check "
                     "audio_set_callbacks/audio_set_format")
    if s.first_pts == s.last_pts and cb > 1:
        fails.append("pts not advancing")
    h.teardown()
    ok = not fails
    print(f"RESULT smoketest: {'PASS' if ok else 'FAIL'}"
          + ("" if ok else f" ({'; '.join(fails)})"))
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video")
    ap.add_argument("--sfx")
    ap.add_argument("--cycles", type=int, default=1)
    ap.add_argument("--master", type=float, default=0.4)
    ap.add_argument("--max-s", type=float, default=180)
    ap.add_argument("--av-delay-ms", type=int, default=0,
                    help="mp.audio_set_delay compensation")
    ap.add_argument("--device",
                    default="plughw:CARD=Device_1,DEV=0",
                    help="ALSA sink for the single output stream")
    ap.add_argument("--smoketest", action="store_true",
                    help="init real python-vlc binding + 3s callback "
                         "capture, no display needed")
    ap.add_argument("--avselftest", action="store_true",
                    help="deterministic source regression, fake clock")
    a = ap.parse_args()
    if a.avselftest:
        avselftest()
    if a.smoketest:
        target = a.video or a.sfx
        if not target or not os.path.isfile(target):
            print("smoketest needs --video or --sfx"); sys.exit(2)
        smoketest(target)
    if not a.video or not a.sfx:
        print("required: --video and --sfx (or --smoketest)")
        sys.exit(2)
    for f in (a.video, a.sfx):
        if not os.path.isfile(f):
            print(f"missing media: {f}"); sys.exit(2)
    if not __import__("shutil").which("aplay"):
        print("aplay required"); sys.exit(2)

    import vlc
    h = AVHarness(vlc, a.video, a.sfx, a.master,
                  device=a.device)
    if a.av_delay_ms:
        h.player.audio_set_delay(a.av_delay_ms * 1000)
        print(f"  av_delay set to {a.av_delay_ms}ms")
    print(f"PoC-B av: video={os.path.basename(a.video)} "
          f"cycles={a.cycles} master={a.master} "
          f"mix={M.mix_engine()}", flush=True)

    import signal
    def bye(*_):
        h.mx.running = False
        h.mx.quit_when_idle = True
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    scn = threading.Thread(target=scenario,
                           args=(h, a.video, a.sfx, a.cycles),
                           daemon=True)
    scn.start()
    h.mx.run(a.max_s)
    scn.join(timeout=5)
    h.teardown()

    s_all = h.mx.history + list(h.mx.sources.values())
    vlc_srcs = [s for s in s_all if isinstance(s, VLCSource)]
    und = (M.stats["aplay_underruns"] + M.stats["src_underruns"])
    holders = pcm_holders()
    own = {str(h.mx.out.pid)} if h.mx.out and hasattr(
        h.mx.out, "pid") else set()
    print("\n======== PoC-B STATS ========")
    print(f"mix engine   : {M.mix_engine()}")
    print(f"output_opens : {M.stats['output_opens']}  (must be 1)")
    print(f"writes       : {M.stats['writes']}  "
          f"bytes={M.stats['bytes']}")
    print(f"underruns    : sink={M.stats['aplay_underruns']} "
          f"src={M.stats['src_underruns']} "
          f"late={M.stats['late_writes']}")
    print(f"limiter      : {M.stats['limiter_events']} frames")
    print(f"errors       : {M.stats['errors'] or 'none'}")
    for s in vlc_srcs:
        acct = s.accounting()
        print(f"  vlc src#{s.id}: state={s.state} cb={s.cb_frames} "
              f"rx={acct['rx_bytes']}B/{acct['rx_frames']}f "
              f"enq={acct['enqueued']} delivered={acct['delivered']} "
              f"queued={acct['queued']} dropped={acct['dropped']} "
              f"pend={acct['pend_bytes']}B "
              f"balanced={acct['balanced']} "
              f"lag=[{s.lag_min * 1e3:+.0f},{s.lag_max * 1e3:+.0f}]ms")
    print(f"pcm_holders at exit: {sorted(holders)} "
          f"(aplay pid={sorted(own)})")
    ok = (M.stats["output_opens"] == 1 and not M.stats["errors"]
          and und == 0
          and all(s.state == "finished" for s in vlc_srcs)
          and all(s.delivered > 0 for s in vlc_srcs)
          and all(s.dropped == 0 for s in vlc_srcs)
          and all(s.accounting()["balanced"] for s in vlc_srcs)
          and len(holders) <= 1)
    print(f"RESULT av-poc: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
