#!/usr/bin/env python3
"""PoC B2 — predecoded synchronized audiovisual playback.

Approach B: character video runs through libVLC in VIDEO-ONLY mode
(--no-audio — no aout, no callbacks, no deadlock surface) while the
embedded audio is PREDECODED by ffmpeg into the validated PoC-A
mixer as a normal Source. Coordinated start: the audio source is
ARMED the moment the player reports State.Playing, so video and
dialogue begin together within a measured constant offset.

Why not callbacks (physical evidence): libVLC amem delivers PCM at
decode speed, not presentation pace — 29.4% of dialogue was lost to
queue saturation/overflow and resyncs of -270/+980 ms were needed.
Prerecorded media doesn't need real-time extraction at all.

Sync instrumentation: per-second media_time vs delivered-audio-ms
(drift), arm-offset, per-source accounting. The mixer is unchanged —
one aplay stream, everything else is a source.

Usage:
  av_pre_poc.py --video santa.mp4 --sfx bells.mp3 [--cycles 1]
"""
import argparse, math, os, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mixer_poc as M


def audio_start_offset(path):
    """Embedded audio stream start_time (s) — preserve original
    timing: offset>0 means silence must precede the PCM."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=start_time",
             "-of", "csv=p=0", path],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=5)
        v = r.stdout.strip().split("\n")[0]
        return max(0.0, float(v)) if v and v != "N/A" else 0.0
    except Exception:
        return 0.0


def audio_duration_frames(path):
    """Expected delivered PCM frames (duration*50) for accounting."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=duration",
             "-of", "csv=p=0", path],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=5)
        v = r.stdout.strip().split("\n")[0]
        dur = float(v) if v and v != "N/A" else 0.0
        return int(dur * 50) if dur else None
    except Exception:
        return None


def pcm_holders():
    holders = set()
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    try:
                        if os.readlink(
                                f"/proc/{pid}/fd/{fd}").startswith(
                                    "/dev/snd/pcm"):
                            holders.add(pid)
                    except OSError:
                        pass
            except OSError:
                pass
    except OSError:
        pass
    return holders


class PredecodedSource(M.Source):
    """PoC-A source with two additions:
      - `armed` gate: take() yields silence ('fill') until the VIDEO
        player confirms Playing — the co-start primitive.
      - start-offset padding: silence frames prepended when the
        embedded audio stream starts late (start_time>0)."""
    def __init__(self, path, bus, vol, start_offset_s=0.0):
        super().__init__(path, bus, vol)
        self.armed = False
        self.start_offset_s = start_offset_s
        pad = int(start_offset_s * M.RATE * M.CH * M.SW
                  / M.FRAME_BYTES)
        if pad > 0:
            for _ in range(pad):
                self.buf.append(M.SILENCE)
            print(f"  src#{self.id}: audio start_offset="
                  f"{start_offset_s:.3f}s -> {pad} silence frames "
                  f"prepended", flush=True)
        self.armed_at = None
        self.frames = self.nz = 0
        self.peak_in = self.peak_out = self.recent_peak = 0
        self.rss = 0.0
        self.underruns = self.fills = 0

    def arm(self):
        self.armed = True
        self.armed_at = time.monotonic()

    def take(self):
        if not self.armed:
            return "fill"               # pre-video silence — gated,
            # NOT starvation; the decoder prebuffers meanwhile
        return super().take()


class AVPreHarness:
    def __init__(self, vlc_mod, master, device,
                 av_sync_ms=0, no_video=False):
        self.vlc = vlc_mod
        args = ["--no-video-title-show", "--quiet", "--no-audio"]
        if no_video:
            args.append("--no-video")
        elif os.environ.get("MM_FULLSCREEN", "1") != "0":
            args.append("--fullscreen")
        self.inst = vlc_mod.Instance(*args)
        self.player = self.inst.media_player_new()
        self.mx = M.Mixer("alsa", device, master=master)
        self.av_sync_ms = av_sync_ms      # >0: delay VIDEO vs audio
        self.arm_offset_ms = 0.0

    def play_clip(self, path, vol=1.0, arm_timeout=3.0):
        """Predecode audio + start video; co-start with configurable
        AV compensation:
          av_sync_ms > 0 → video PAUSED that long after Playing so
            audio (already flowing) catches up — for video-ahead.
          av_sync_ms < 0 → audio armed BEFORE the Playing
            confirmation (early-arm) — for audio-ahead.
        25 ms increments recommended by the commissioning spec."""
        off = audio_start_offset(path)
        s = PredecodedSource(path, "character_media", vol,
                             start_offset_s=off)
        s.expected = audio_duration_frames(path)
        self.mx.sources[s.id] = s
        s.start()                        # decoder prebuffers now
        media = self.inst.media_new(path)
        self.player.set_media(media)
        t0 = time.monotonic()
        self.player.play()
        if self.av_sync_ms < 0:          # early-arm: audio first
            s.arm()
        # co-start: arm when vout/clock are live
        deadline = t0 + arm_timeout
        state = None
        while time.monotonic() < deadline:
            state = self.player.get_state()
            if state == self.vlc.State.Playing:
                break
            time.sleep(0.01)
        if not s.armed:
            s.arm()
        self.arm_offset_ms = (time.monotonic() - t0) * 1e3
        if self.av_sync_ms > 0:
            # hold the video briefly — audio keeps flowing,
            # compensating pipeline latency without dropping samples
            try:
                self.player.set_pause(True)
                time.sleep(self.av_sync_ms / 1000.0)
                self.player.set_pause(False)
            except Exception as e:
                M.note(f"av-sync pause failed: {e}")
        print(f"  src#{s.id} START character_media "
              f"{os.path.basename(path)} (predecoded) "
              f"armed after {self.arm_offset_ms:.0f}ms "
              f"sync={self.av_sync_ms:+d}ms "
              f"expect={s.expected}f state={state}", flush=True)
        return s.id

    def monitor(self, dur_s):
        t0 = time.monotonic()
        while time.monotonic() - t0 < dur_s:
            s = getattr(self, "active", None)
            if s is None:
                break
            mt = self.player.get_time()
            if mt < 0:
                # Ended state reports -1 — NOT a valid sync sample
                print("  sync t=ended (media position -1 ignored)",
                      flush=True)
                break
            delivered = s.frames * 20
            print(f"  sync t={mt}ms audio_delivered={delivered}ms "
                  f"Δ={mt - delivered}ms q={len(s.buf)} "
                  f"fills={s.fills} undr={s.underruns} "
                  f"pcm={sorted(pcm_holders())}", flush=True)
            time.sleep(1.0)

    def teardown(self):
        """Bounded stop — wait for a terminal state so GC teardown
        can't race a live player (native crash on exit is a known
        python-vlc hazard)."""
        try:
            self.player.stop()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2.0:
                if self.player.get_state() in (
                        self.vlc.State.Stopped,
                        self.vlc.State.Ended,
                        self.vlc.State.Error):
                    break
                time.sleep(0.02)
        except Exception as e:
            M.note(f"teardown: {e}")


def scenario(h, video, sfx, cycles, video_vol, sfx_vol):
    for c in range(cycles):
        print(f"\n=== pre cycle {c + 1}/{cycles} ===", flush=True)
        sid = h.play_clip(video, vol=video_vol)
        h.active = h.mx.sources[sid]
        threading.Thread(target=h.monitor, args=(15,), daemon=True
                         ).start()
        time.sleep(1.5)
        b = h.mx.play(sfx, "sfx", sfx_vol)
        time.sleep(1.0)
        h.mx.set_vol(b, min(2.0, sfx_vol * 1.5))  # gain adjust demo
        time.sleep(0.8)
        h.mx.duck("sfx", 0.80, hold_s=1.2)
        time.sleep(1.5)
        if not M.wait_end(h.mx, b, 8):
            h.mx.stop(b)
            M.wait_end(h.mx, b, 2)
        M.wait_end(h.mx, sid, 60)
        h.player.stop()
        time.sleep(0.5)
    h.mx.finish()


def selftest():
    """Deterministic: arm gate, offset padding, EOF — no hardware."""
    import tempfile
    fails = []
    tmp = tempfile.mkdtemp(prefix="mm-pre-")
    w = os.path.join(tmp, "t.wav")
    M._mk_wav(w, 440, 1.0)

    s = PredecodedSource(w, "character_media", 1.0,
                         start_offset_s=0.1)
    s.start()                       # launches the decoder thread
    # 5 pad frames (0.1s) must come first, unarmed → fill
    if s.take() != "fill":
        fails.append("unarmed take should be 'fill'")
    s.arm()
    t = s.take()
    if t != M.SILENCE:
        fails.append("offset pad frames not delivered first")
    # drain pads + content (consumed faster than decode is fine —
    # take() returns bytes until buf empties then 'fill'/'empty'/None
    # only after eof; drive the decoder:
    frames = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 8:
        t = s.take()
        if t is None:
            break
        if isinstance(t, bytes):
            frames += 1
        else:
            time.sleep(0.01)
    # 1s content (50) + 0.1s pad (5) = 55; one pad was consumed by
    # the arm-check take above → loop must deliver 54.
    if frames != 54:
        fails.append(f"total frames {frames+1} != 55 (50+5 pad)")
    # unarmed→armed on a fresh source with no offset
    s2 = PredecodedSource(w, "sfx", 1.0)
    s2.start()
    s2.arm()
    n = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 8:
        t = s2.take()
        if t is None:
            break
        if isinstance(t, bytes):
            n += 1
        else:
            time.sleep(0.01)
    if n != 50:
        fails.append(f"plain source frames {n} != 50")
    ok = not fails
    print(f"RESULT preselftest: {'PASS' if ok else 'FAIL'}"
          + ("" if ok else f"  ({'; '.join(fails)})"))
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video")
    ap.add_argument("--sfx")
    ap.add_argument("--device",
                    default="plughw:CARD=Device_1,DEV=0")
    ap.add_argument("--cycles", type=int, default=1)
    ap.add_argument("--master", type=float, default=0.4)
    ap.add_argument("--video-vol", type=float, default=1.0,
                    help="character_media source gain")
    ap.add_argument("--sfx-vol", type=float, default=1.0,
                    help="sfx source gain")
    ap.add_argument("--av-sync-ms", type=int, default=0,
                    help="+N delays video after Playing (video-ahead "
                         "compensation), -N arms audio before Playing; "
                         "25ms increments")
    ap.add_argument("--max-s", type=float, default=180)
    ap.add_argument("--preselftest", action="store_true")
    ap.add_argument("--smoketest", action="store_true",
                    help="ffmpeg decode + vlc --no-audio init only")
    a = ap.parse_args()
    if a.preselftest:
        selftest()
    for f in (a.video, a.sfx):
        if not f or not os.path.isfile(f):
            print(f"missing media: {f}"); sys.exit(2)
    import shutil
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg+ffprobe required"); sys.exit(2)
    if not shutil.which("aplay"):
        print("aplay required"); sys.exit(2)

    import vlc
    h = AVPreHarness(vlc, a.master, a.device,
                     av_sync_ms=a.av_sync_ms)
    if a.smoketest:
        import traceback
        fails = []
        try:
            off = audio_start_offset(a.video)
            sid = h.play_clip(a.video)
            s = h.mx.sources[sid]
            t0 = time.monotonic()
            time.sleep(2.0)
            # consume like the mixer would (armed source → frames)
            consumed = 0
            for _ in range(60):
                t = s.take()
                if isinstance(t, bytes):
                    consumed += 1
                    s.frames += 1
                time.sleep(0.02)
            proc_rc = s.proc.poll() if s.proc else None
            dec_alive = s.thread.is_alive()
            checks = [
                ("source registered", s.id in h.mx.sources,
                 "id in mx.sources", sid),
                ("armed after Playing", s.armed, "True", s.armed),
                ("arm offset < 1000ms", h.arm_offset_ms < 1000,
                 "<1000", h.arm_offset_ms),
                ("decoder thread alive/eof",
                 dec_alive or s.eof, "alive|eof",
                 f"alive={dec_alive} eof={s.eof} "
                 f"err={s.dec_err}"),
                ("pcm buffered or consumed",
                 len(s.buf) + consumed > 0, ">0",
                 f"buf={len(s.buf)} consumed={consumed}"),
                ("player Playing or ended",
                 h.player.get_state() in (
                     vlc.State.Playing, vlc.State.Ended,
                     vlc.State.Opening, vlc.State.Buffering),
                 "Playing..Ended", h.player.get_state()),
                ("media position advancing",
                 h.player.get_time() >= 0, ">=0",
                 h.player.get_time()),
                ("ffmpeg not crashed",
                 proc_rc in (None, 0), "None|running|0",
                 proc_rc),
                ("pcm holders <= 1", len(pcm_holders()) <= 1,
                 "<=1", sorted(pcm_holders())),
            ]
            for name, cond, exp, act in checks:
                tag = "OK" if cond else "FAIL"
                print(f"  [{tag}] {name}: expect {exp} got {act}",
                      flush=True)
                if not cond:
                    fails.append(name)
            if s.dec_err:
                fails.append(f"decoder error: {s.dec_err}")
        except Exception:
            traceback.print_exc()
            fails.append("exception during smoketest")
        finally:
            h.teardown()
        ok = not fails
        print(f"RESULT smoketest: {'PASS' if ok else 'FAIL'}"
              + ("" if ok else f"  ({'; '.join(map(str, fails))})"))
        sys.exit(0 if ok else 1)

    print(f"PoC-B2 predecoded av: {os.path.basename(a.video)} "
          f"cycles={a.cycles} master={a.master} "
          f"mix={M.mix_engine()}", flush=True)
    import signal
    def bye(*_):
        h.mx.running = False
        h.mx.quit_when_idle = True
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    scn = threading.Thread(target=scenario,
                           args=(h, a.video, a.sfx, a.cycles,
                                 a.video_vol, a.sfx_vol),
                           daemon=True)
    scn.start()
    h.mx.run(a.max_s)
    scn.join(timeout=5)
    h.teardown()

    seen, s_all = set(), []
    for s in h.mx.history + list(h.mx.sources.values()):
        if s.id not in seen:            # finished sources live in both
            seen.add(s.id)
            s_all.append(s)
    pre = [s for s in s_all if isinstance(s, PredecodedSource)]
    und = (M.stats["aplay_underruns"] + M.stats["src_underruns"])
    holders = pcm_holders()
    print("\n======== PoC-B2 STATS ========")
    print(f"mix engine   : {M.mix_engine()}")
    print(f"output_opens : {M.stats['output_opens']}  (must be 1)")
    print(f"writes       : {M.stats['writes']}  "
          f"bytes={M.stats['bytes']}")
    print(f"underruns    : sink={M.stats['aplay_underruns']} "
          f"src={M.stats['src_underruns']} "
          f"late={M.stats['late_writes']}")
    print(f"arm offset   : {h.arm_offset_ms:.0f}ms")
    print(f"limiter      : {M.stats['limiter_events']} frames")
    print(f"errors       : {M.stats['errors'] or 'none'}")
    for s in pre:                       # single table — no dup rows
        exp = getattr(s, "expected", None)
        pct = (100.0 * s.frames / exp) if exp else 0.0
        print(f"  src#{s.id} {s.bus} {s.state} "
              f"{s.frames}/{exp or '?'}f ({pct:.0f}%) "
              f"nz={s.nz} fills={s.fills} undr={s.underruns} "
              f"pk_out={s.peak_out} off={s.start_offset_s:.3f}s")
    print(f"output level : peak={M.stats['out_peak']} "
          f"({20 * math.log10(max(1, M.stats['out_peak']) / 32767.0):+.1f} dBFS)")
    print(f"pcm_holders at exit: {sorted(holders)}")
    ok = (M.stats["output_opens"] == 1 and not M.stats["errors"]
          and und == 0
          and all(s.state == "finished" for s in pre)
          and all(s.frames > 0 for s in pre)
          and len(holders) <= 1)
    print(f"RESULT av-pre-poc: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
