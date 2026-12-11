#!/usr/bin/env python3
"""Shared runner for the playback-architecture PoC battery.

Runs ONE labeled libVLC stream with the exact instance args the
architecture under test would use, then prints a compact RESULT line:
state, audio-track facts, open PCM fd(s), and — when the audio path is
the pipewire/pulse server — whether the stream appeared in `pactl`.

Usage:
  poc_lib.py <media> <seconds> <label> [extra libvlc args...]
Env:
  MM_NO_VIDEO=1   add --no-video (SFX streams)
  MM_VOL=N        output volume percent (default 25 — conservative)
"""
import os, subprocess, sys, time

def pcm_fds():
    try:
        out = []
        for f in os.listdir("/proc/self/fd"):
            try:
                t = os.readlink(f"/proc/self/fd/{f}")
                if t.startswith("/dev/snd/pcmC") and t.endswith("p"):
                    out.append(t)
            except OSError:
                pass
        return out
    except OSError:
        return []

def pulse_streams():
    try:
        rt = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        r = subprocess.run(
            ["pactl", "list", "short", "sink-inputs"],
            env={**os.environ, "XDG_RUNTIME_DIR": rt,
                 "PULSE_RUNTIME_PATH": rt + "/pulse"},
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=3)
        return [l.split()[-1] for l in r.stdout.splitlines() if l.strip()]
    except Exception:
        return []

def main():
    path, dur, label = sys.argv[1], float(sys.argv[2]), sys.argv[3]
    extra = sys.argv[4:]
    import vlc
    vol = int(os.environ.get("MM_VOL", "25"))
    args = ["--no-video-title-show", "--quiet"] + list(extra)
    if os.environ.get("MM_NO_VIDEO"):
        args.append("--no-video")
    print(f"[{label}] instance args: {' '.join(args)}")
    inst = vlc.Instance(*args)
    p = inst.media_player_new()
    p.audio_set_volume(vol)
    p.set_media(inst.media_new(path))
    p.play()
    time.sleep(1.5)
    mid = (p.get_state(), p.audio_get_track_count(),
           p.audio_get_track(), pcm_fds(), pulse_streams())
    print(f"[{label}] mid: state={mid[0]} tracks={mid[1]} "
          f"sel={mid[2]} pcm_fds={mid[3]} pulse_in={mid[4]}")
    time.sleep(max(0.0, dur - 1.5))
    end = (p.get_state(), p.audio_get_track_count(),
           p.audio_get_track(), pcm_fds(), pulse_streams())
    p.stop()
    ok = (mid[1] > 0 and mid[2] >= 0
          and (mid[3] or mid[4]))
    print(f"[{label}] end: state={end[0]} tracks={end[1]} "
          f"pcm_fds={end[3]} pulse_in={end[4]}")
    print(f"RESULT {label}: {'PASS' if ok else 'FAIL'} "
          f"(tracks={mid[1]}, sel={mid[2]}, fd={bool(mid[3])}, "
          f"server={bool(mid[4])})")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
