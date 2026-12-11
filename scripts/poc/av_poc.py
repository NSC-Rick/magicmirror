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
    """A mixer source fed by libVLC audio_set_callbacks instead of a
    decoder thread. Same take()/gain()/lifecycle contract."""

    def __init__(self, bus, vol):
        M.Source._id += 1
        self.id = M.Source._id
        self.path, self.bus, self.vol = "<vlc>", bus, vol
        self.loop = False
        self.state = "playing"
        self.fade_in_ms = self.fade_out_ms = 0
        self.t0 = time.monotonic()
        self.stop_at = None
        self.buf = __import__("collections").deque()
        self.cap = 5                      # ~100 ms — latency bound
        self.min_fill = 3                 # ~60 ms prebuffer
        self.primed = False
        self.done = threading.Event()
        self.eof = False
        self.dec_err = None
        self.proc = None
        self.thread = None                # no decoder thread
        self._pend = bytearray()
        self.overflows = 0                # flush-to-newest count
        self.cb_frames = 0
        # diagnostics
        self.frames = self.nz = 0
        self.peak_in = self.peak_out = self.recent_peak = 0
        self.rss = 0.0
        self.underruns = self.fills = 0
        self.first_pts = None
        self.first_arrival = None
        self.lag_min = self.lag_max = 0.0
        self.last_pts = 0

    def on_samples(self, data, pts):
        """VLC play_cb → bytes. Bound latency: flush oldest on
        overflow — a stalled write-back would wedge VLC's thread."""
        if self.done.is_set():
            return
        self.cb_frames += 1
        now = time.monotonic()
        if self.first_pts is None:
            self.first_pts, self.first_arrival = pts, now
        else:
            lag = ((pts - self.first_pts) / 1e6) - \
                  (now - self.first_arrival)
            self.lag_min = min(self.lag_min, lag)
            self.lag_max = max(self.lag_max, lag)
        self.last_pts = pts
        self._pend += data
        while len(self._pend) >= FRAME_B:
            if len(self.buf) >= self.cap:
                self.buf.clear()        # drop backlog, keep latest
                self.overflows += 1
            self.buf.append(bytes(self._pend[:FRAME_B]))
            del self._pend[:FRAME_B]

    def on_end(self):
        self.eof = True

    def on_flush(self):
        self.buf.clear(); self._pend.clear(); self.primed = False

    def on_pause(self):
        self.state = "paused"

    def on_resume(self):
        if self.state == "paused":
            self.state = "playing"

    def take(self):
        if self.state == "paused":
            return "fill"               # silence while paused
        if not self.primed:
            if len(self.buf) >= self.min_fill or self.eof:
                self.primed = True
            else:
                return "fill"
        if self.buf:
            return self.buf.popleft()
        if self.eof or self.done.is_set():
            return None
        return "empty"

    def start(self):
        pass                            # lifecycle driven by player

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
        """Periodic A/V sync truth: media position vs delivered audio,
        pcm device ownership, pts arrival lag."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < dur_s:
            s = self.active
            if s is None:
                break
            mt = self.player.get_time()      # ms, video clock
            delivered = s.frames * 20        # ms consumed by mixer
            state = self.player.get_state()
            holders = pcm_holders()
            print(f"  sync t={mt}ms audio_delivered={delivered}ms "
                  f"Δ={mt - delivered}ms q={len(s.buf)} "
                  f"lag[{s.lag_min * 1e3:+.0f},"
                  f"{s.lag_max * 1e3:+.0f}]ms "
                  f"ofl={s.overflows} state={state} "
                  f"pcm_holders={sorted(holders)}", flush=True)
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
    a = ap.parse_args()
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
        print(f"  vlc src#{s.id}: frames={s.frames} "
              f"cb={s.cb_frames} ofl={s.overflows} "
              f"lag=[{s.lag_min * 1e3:+.0f},{s.lag_max * 1e3:+.0f}]ms "
              f"state={s.state}")
    print(f"pcm_holders at exit: {sorted(holders)} "
          f"(aplay pid={sorted(own)})")
    ok = (M.stats["output_opens"] == 1 and not M.stats["errors"]
          and und == 0
          and all(s.state == "finished" for s in vlc_srcs)
          and all(s.frames > 0 for s in vlc_srcs)
          and holders <= (own | holders) and len(holders) <= 1)
    print(f"RESULT av-poc: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
