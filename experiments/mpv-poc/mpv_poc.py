#!/usr/bin/env python3
"""Magic Mirror — MPV persistent-display proof of concept (MM-012 / v0.3).

Standalone evaluation harness. Does NOT touch the Magic Mirror runtime —
launch it directly over SSH:

    python3 mpv_poc.py --media-dir ~/magicmirror-data/media

It launches ONE mpv instance with a persistent fullscreen window and drives
it over the JSON IPC socket. The mpv window lives for mpv's whole lifetime,
so clip swaps never unmap a surface — the core hypothesis this PoC tests.

Requirements: mpv installed; optional: xprop/xwininfo (window-presence
measurement on X11/XWayland), grim or wf-recorder (Wayland capture),
ffmpeg (x11grab capture), wlr-randr/xrandr (geometry diagnostics).

Interactive commands are listed by `help` inside the REPL.
"""

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

SOCK = "/tmp/mpv-poc.sock"
LOG = "/tmp/mpv-poc-mpv.log"

# ---------------------------------------------------------------------------
# minimal PNG writer (black frame) — no image library needed
# ---------------------------------------------------------------------------

def _chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data +
            struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def black_png(path, w=64, h=64):
    row = b"\x00\x00\x00" * w
    raw = b"".join(b"\x00" + row for _ in range(h))
    png = (b"\x89PNG\r\n\x1a\n"
           + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + _chunk(b"IDAT", zlib.compress(raw))
           + _chunk(b"IEND", b""))
    Path(path).write_bytes(png)
    return path


# ---------------------------------------------------------------------------
# JSON IPC client
# ---------------------------------------------------------------------------

class MpvIpc:
    """Line-delimited JSON over a unix socket. Replies matched by
    request_id; events dispatched to registered callbacks."""

    def __init__(self, sock_path, on_event=None):
        self.sock_path = sock_path
        self.on_event = on_event or (lambda name, ev: None)
        self._next_id = 0
        self._pending = {}
        self._lock = threading.Lock()
        self._sock = None
        self._buf = b""
        self.connected = threading.Event()

    def connect(self, timeout=5.0):
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        self._sock.connect(self.sock_path)
        self._sock.settimeout(0.5)
        self.connected.set()
        threading.Thread(target=self._reader, daemon=True).start()

    def close(self):
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass
        self.connected.clear()

    def _reader(self):
        while self.connected.is_set():
            try:
                data = self._sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            self._buf += data
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "event" in msg:
                    try:
                        self.on_event(msg["event"], msg)
                    except Exception:
                        pass
                else:
                    rid = msg.get("request_id")
                    if rid in self._pending:
                        self._pending[rid].setdefault(
                            "response", msg)["ev"].set()
        self.connected.clear()

    def command(self, *cmd, timeout=5.0):
        """Send a command, return mpv's reply dict (raises on error)."""
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            ev = threading.Event()
            self._pending[rid] = {"ev": ev}
        payload = (json.dumps({"command": list(cmd),
                               "request_id": rid}) + "\n").encode()
        try:
            self._sock.sendall(payload)
        except OSError as e:
            raise RuntimeError(f"ipc send failed: {e}")
        if not ev.wait(timeout):
            self._pending.pop(rid, None)
            raise RuntimeError(f"ipc timeout for {cmd[0]}")
        msg = self._pending.pop(rid)["response"]
        if msg.get("error") != "success":
            raise RuntimeError(f"{cmd[0]}: {msg.get('error')}")
        return msg

    def get(self, prop, timeout=5.0):
        return self.command("get_property", prop,
                            timeout=timeout).get("data")

    def set(self, prop, value):
        return self.command("set_property", prop, value)


# ---------------------------------------------------------------------------
# display-geometry diagnostics (subset of runtime diagnostics, standalone)
# ---------------------------------------------------------------------------

def probe_display(env):
    out = {"session": None, "width": None, "height": None, "source": None}
    if env.get("WAYLAND_DISPLAY") and shutil.which("wlr-randr"):
        try:
            r = subprocess.run(["wlr-randr"], env=env, capture_output=True,
                               text=True, timeout=5)
            txt = r.stdout
            import re
            m = re.search(r"(\d+)x(\d+) px,.*?current", txt)
            tf = re.search(r"Transform:\s*(\w+)", txt)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
                deg = tf.group(1) if tf else "normal"
                if deg in ("90", "270", "left", "right"):
                    w, h = h, w
                out.update(width=w, height=h, source="wlr-randr",
                           transform=deg, session="wayland")
        except Exception:
            pass
    if out["width"] is None and shutil.which("xrandr"):
        try:
            r = subprocess.run(["xrandr", "--query"], env=env,
                               capture_output=True, text=True, timeout=5)
            import re
            m = re.search(r"current\s+(\d+)\s+x\s+(\d+)", r.stdout)
            if m:
                out.update(width=int(m.group(1)), height=int(m.group(2)),
                           source="xrandr")
            if out["session"] is None:
                out["session"] = "x11"
        except Exception:
            pass
    if out["width"] and out["height"]:
        out["orientation"] = ("portrait" if out["height"] > out["width"]
                              else "landscape")
    return out


# ---------------------------------------------------------------------------
# window-presence watcher (desktop-exposure detector — X11/XWayland only)
# ---------------------------------------------------------------------------

class WindowWatcher:
    """Polls _NET_CLIENT_LIST for our client's XID. On Wayland-native
    clients this is unavailable — the watcher reports `supported: False`
    and the stress test relies on screen recording + observation instead."""

    def __init__(self, env, match="mpv-poc"):
        self.env = env
        self.match = match
        self.supported = shutil.which("xprop") is not None
        self.wid = None
        self.gaps = []            # [(t_start, t_end)] windows of absence
        self._absent_since = None
        self._stop = threading.Event()
        self._thread = None

    def _clients(self):
        try:
            r = subprocess.run(["xprop", "-root", "_NET_CLIENT_LIST"],
                               env=self.env, capture_output=True, text=True,
                               timeout=3)
            return [w.strip() for w in
                    r.stdout.split("#", 1)[-1].split(",") if w.strip()]
        except Exception:
            return []

    def _wid_name(self, wid):
        try:
            r = subprocess.run(["xprop", "-id", wid, "WM_NAME",
                                "_NET_WM_NAME"], env=self.env,
                               capture_output=True, text=True, timeout=3)
            return r.stdout
        except Exception:
            return ""

    def find_wid(self):
        for wid in self._clients():
            if self.match.lower() in self._wid_name(wid).lower():
                return wid
        return None

    def start(self):
        if not self.supported:
            return
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    def _poll(self):
        while not self._stop.is_set():
            if self.wid is None:
                self.wid = self.find_wid()
            else:
                present = self.wid in self._clients()
                now = time.time()
                if not present and self._absent_since is None:
                    self._absent_since = now
                elif present and self._absent_since is not None:
                    self.gaps.append(
                        (self._absent_since, now,
                         now - self._absent_since))
                    self._absent_since = None
            time.sleep(0.02)   # 50 Hz presence sampling

    def stop(self):
        self._stop.set()

    def report(self):
        if not self.supported:
            return {"supported": False,
                    "note": "xprop missing or Wayland-native client — use "
                            "screen recording + physical observation"}
        return {"supported": True, "wid": self.wid,
                "absence_gaps": self.gaps,
                "total_absence_ms": round(
                    sum(g[2] for g in self.gaps) * 1000, 1)}


# ---------------------------------------------------------------------------
# mpv display process
# ---------------------------------------------------------------------------

class MpvDisplay:
    """One long-lived mpv with a persistent fullscreen window."""

    def __init__(self, env, black_frame, monitor=True, relaunch_delay=0.7,
                 x11=False):
        self.env = dict(env)
        if x11:
            self.env.pop("WAYLAND_DISPLAY", None)
            self.env.setdefault("DISPLAY", ":0")
        self.black_frame = str(black_frame)
        self.monitor = monitor
        self.relaunch_delay = relaunch_delay
        self.proc = None
        self.ipc = None
        self._intentional_exit = False
        self.events = []                 # (ts, name, detail)
        self._event_counts = {}
        self._cond = threading.Condition()
        self._watch_thread = None
        self._stop_watch = threading.Event()
        self._quit_flag = False

    # -- lifecycle --------------------------------------------------------

    def _mpv_cmd(self):
        cmd = [
            "mpv",
            "--idle=yes",
            "--force-window=immediate",
            "--keep-open=yes",             # retain last frame at EOF
            "--fs", "--no-border", "--ontop",
            "--cursor-autohide=500",
            "--no-osc", "--no-osd-bar", "--osd-level=0",
            "--no-input-default-bindings",
            "--image-display-duration=inf",
            "--hwdec=auto-safe",
            "--x11-name=mpv-poc",
            "--wayland-app-id=mpv-poc",
            f"--input-ipc-server={SOCK}",
            f"--log-file={LOG}",
            "--quiet",
        ]
        return cmd

    def launch(self):
        Path(SOCK).unlink(missing_ok=True)
        self._intentional_exit = False
        self.proc = subprocess.Popen(
            self._mpv_cmd(), env=self.env,
            stdin=subprocess.DEVNULL)
        deadline = time.time() + 8
        while time.time() < deadline and not Path(SOCK).exists():
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"mpv exited {self.proc.returncode} — see {LOG}")
            time.sleep(0.05)
        self.ipc = MpvIpc(SOCK, on_event=self._on_event)
        self.ipc.connect()
        self._record("launch", {"pid": self.proc.pid})

    def start_monitor(self):
        if self._watch_thread:
            return
        self._watch_thread = threading.Thread(
            target=self._monitor, daemon=True)
        self._watch_thread.start()

    def _monitor(self):
        while not self._stop_watch.is_set():
            time.sleep(0.2)
            if self.proc and self.proc.poll() is not None:
                rc = self.proc.returncode
                self._record("proc_exit", {"rc": rc})
                if self._intentional_exit or self._quit_flag:
                    continue
                self._record("unexpected_exit", {"rc": rc})
                try:
                    self.ipc.close()
                except Exception:
                    pass
                time.sleep(self.relaunch_delay)
                try:
                    self.launch()
                    self.black()
                    self._record("relaunched", {})
                except Exception as e:
                    self._record("relaunch_failed", {"error": str(e)})

    # -- events -----------------------------------------------------------

    def _on_event(self, name, ev):
        detail = {}
        if name == "end-file":
            detail = {"reason": ev.get("reason"),
                      "error": ev.get("error")}
            if ev.get("reason") == "error" or \
                    ev.get("error") not in (None, "success"):
                self._record("playback_error", detail)
                # error → recover to pure black automatically
                try:
                    self.black()
                except Exception:
                    pass
        self._event_counts[name] = self._event_counts.get(name, 0) + 1
        self._record(name, detail)
        with self._cond:
            self._cond.notify_all()

    def _record(self, name, detail):
        self.events.append((time.time(), name, detail))
        if len(self.events) > 20000:
            self.events = self.events[-10000:]

    def wait_event(self, name, since_idx=0, timeout=5.0):
        """Wait for a named event recorded after index since_idx."""
        end = time.time() + timeout
        while time.time() < end:
            with self._cond:
                for i in range(since_idx, len(self.events)):
                    if self.events[i][1] == name:
                        return self.events[i]
                self._cond.wait(timeout=0.2)
        return None

    # -- commands ---------------------------------------------------------

    def play(self, path, loop=False):
        self.ipc.set("loop-file", "inf" if loop else "no")
        self.ipc.command("loadfile", str(path), "replace")

    def black(self):
        self.ipc.set("loop-file", "inf")
        self.ipc.set("keep-open", "yes")
        self.ipc.command("loadfile", self.black_frame, "replace")

    def idle(self):
        """mpv's own idle surface (no media) — evaluates the compositor
        view of an 'empty' persistent window."""
        self.ipc.command("stop")

    def hold(self):
        """Ensure the last frame stays at EOF (keep-open already on)."""
        self.ipc.set("keep-open", "yes")

    def mode(self, mode):
        if mode == "fit":
            self.ipc.set("keepaspect", True)
            self.ipc.set("panscan", 0.0)
            self.ipc.set("video-aspect-override", "no")
        elif mode == "fill":
            self.ipc.set("keepaspect", True)
            self.ipc.set("panscan", 1.0)   # cover window, crop overflow
        elif mode == "stretch":
            self.ipc.set("keepaspect", False)
            self.ipc.set("panscan", 0.0)
        else:
            raise ValueError("mode must be fit|fill|stretch")

    def zoom(self, delta=None, absolute=None):
        if absolute is not None:
            self.ipc.set("video-zoom", float(absolute))
        else:
            cur = self.ipc.get("video-zoom") or 0.0
            self.ipc.set("video-zoom", cur + float(delta))

    def pan(self, dx=0.0, dy=0.0):
        self.ipc.set("video-pan-x",
                     (self.ipc.get("video-pan-x") or 0.0) + dx)
        self.ipc.set("video-pan-y",
                     (self.ipc.get("video-pan-y") or 0.0) + dy)

    def reset_view(self):
        for k, v in (("video-zoom", 0.0), ("video-pan-x", 0.0),
                     ("video-pan-y", 0.0)):
            self.ipc.set(k, v)
        self.mode("fit")

    def maintenance(self):
        """Intentional surface teardown — desktop becomes accessible."""
        self._intentional_exit = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self._record("maintenance", {})

    def resume(self):
        self.launch()
        self.black()
        self._record("resume", {})

    def kill(self):
        """Simulate a crash — SIGKILL; monitor should relaunch to black."""
        if self.proc:
            self.proc.kill()
            self._record("sigkill_sent", {"pid": self.proc.pid})

    def shutdown(self):
        self._quit_flag = True
        self._intentional_exit = True
        self._stop_watch.set()
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
        except Exception:
            pass
        try:
            self.ipc.close()
        except Exception:
            pass

    # -- diagnostics -------------------------------------------------------

    def diag(self):
        out = {"alive": bool(self.proc and self.proc.poll() is None),
               "pid": self.proc.pid if self.proc else None}
        if self.ipc and self.ipc.connected.is_set():
            for p in ("mpv-version", "current-vo", "hwdec-current",
                      "path", "idle-active", "duration", "time-pos",
                      "percent-pos", "loop-file", "keep-open", "panscan",
                      "keepaspect", "video-zoom", "video-pan-x",
                      "video-pan-y", "estimated-vf-fps", "paused-for-cache"):
                try:
                    out[p] = self.ipc.get(p, timeout=2)
                except Exception:
                    out[p] = None
        out["event_counts"] = dict(self._event_counts)
        return out


# ---------------------------------------------------------------------------
# resource sampling
# ---------------------------------------------------------------------------

class Sampler(threading.Thread):
    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid = pid
        self.samples = []          # (ts, cpu_frac, rss_kb)
        self._stop = threading.Event()
        self._last = None

    def _tick(self):
        try:
            stat = Path(f"/proc/{self.pid}/stat").read_text().split()
            utime, stime = int(stat[13]), int(stat[14])
            rss = 0
            for line in Path(f"/proc/{self.pid}/status").read_text().splitlines():
                if line.startswith("VmRSS"):
                    rss = int(line.split()[1])
            return utime + stime, rss
        except (OSError, IndexError, ValueError):
            return None, None

    def run(self):
        while not self._stop.is_set():
            j, rss = self._tick()
            now = time.time()
            if j is not None and self._last:
                dt = now - self._last[0]
                cpu = (j - self._last[1]) / os.sysconf("SC_CLK_TCK") / dt
                self.samples.append((now, cpu, rss))
            if j is not None:
                self._last = (now, j)
            self._stop.wait(0.5)

    def stop(self):
        self._stop.set()

    def summary(self):
        if not self.samples:
            return {}
        cpu = [s[1] for s in self.samples]
        rss = [s[2] for s in self.samples if s[2]]
        return {
            "cpu_pct_avg": round(statistics.mean(cpu) * 100, 1),
            "cpu_pct_max": round(max(cpu) * 100, 1),
            "rss_mb_avg": round(statistics.mean(rss) / 1024, 1),
            "rss_mb_max": round(max(rss) / 1024, 1),
        }


# ---------------------------------------------------------------------------
# stress test
# ---------------------------------------------------------------------------

def stress_test(disp, assets, n=100, dwell=0.15, recorder=None):
    """Alternate loadfile between assets; measure send→playback-restart
    (first-frame) latency, errors, resource use, window gaps."""
    print(f"stress: {n} transitions over {len(assets)} assets "
          f"(dwell {dwell}s) — Ctrl+C to abort")
    results = {"transitions": [], "errors": [],
               "video_reconfig": 0}
    sampler = Sampler(disp.proc.pid) if disp.proc else None
    if sampler:
        sampler.start()
    watcher = WindowWatcher(disp.env)
    watcher.start()
    rec_proc = start_recording(recorder, disp.env) if recorder else None
    t_start = time.time()
    try:
        for i in range(n):
            path = assets[i % len(assets)]
            since = len(disp.events)
            t0 = time.time()
            try:
                disp.ipc.command("loadfile", str(path), "replace")
            except RuntimeError as e:
                results["errors"].append({"i": i, "error": str(e)})
                continue
            ev = disp.wait_event("playback-restart", since_idx=since,
                                 timeout=5)
            t_first = ev[0] if ev else None
            results["transitions"].append({
                "i": i, "file": os.path.basename(str(path)),
                "load_ms": round((time.time() - t0) * 1000, 1),
                "first_frame_ms": (
                    round((t_first - t0) * 1000, 1) if t_first else None),
            })
            time.sleep(dwell)
    except KeyboardInterrupt:
        print("\naborted")
    results["duration_s"] = round(time.time() - t_start, 1)
    results["resources"] = sampler.summary() if sampler else {}
    results["window"] = watcher.report()
    watcher.stop()
    if sampler:
        sampler.stop()
    if rec_proc:
        rec_proc.terminate()
        results["recording"] = str(recorder)
    results["event_counts"] = dict(disp._event_counts)
    ff = [t["first_frame_ms"] for t in results["transitions"]
          if t["first_frame_ms"] is not None]
    if ff:
        results["first_frame_ms"] = {
            "min": round(min(ff), 1),
            "median": round(statistics.median(ff), 1),
            "p95": round(sorted(ff)[int(len(ff) * .95) - 1], 1),
            "max": round(max(ff), 1)}
    return results


def start_recording(out_path, env):
    """Continuous screen capture for post-hoc review — wf-recorder on
    wlroots Wayland, ffmpeg x11grab on X11."""
    if env.get("WAYLAND_DISPLAY") and shutil.which("wf-recorder"):
        return subprocess.Popen(["wf-recorder", "-f", out_path],
                                env=env)
    if env.get("DISPLAY") and shutil.which("ffmpeg"):
        d = env.get("DISPLAY", ":0")
        return subprocess.Popen(
            ["ffmpeg", "-y", "-f", "x11grab", "-framerate", "30",
             "-i", d, "-pix_fmt", "yuv420p", out_path],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("no screen recorder available (want wf-recorder or ffmpeg)")
    return None


# ---------------------------------------------------------------------------
# interactive CLI
# ---------------------------------------------------------------------------

HELP = """
commands:
  a | b                  play asset A / B (from --media-a/--media-b)
  play <file>            play a file once
  loop <file|a|b>        loop a file (idle animation)
  hold <file|a|b>        play once, retain final frame (keep-open)
  black                  pure black surface (looped black PNG)
  idle                   mpv idle surface (stop — evaluate alt. black)
  fit | fill | stretch   scaling mode
  zoom+ | zoom-          scale ±10%  (video-zoom ±0.1)
  zoom <f>               set absolute log2 zoom
  left|right|up|down     pan 2% of frame (video-pan-x/y)
  pan <dx> <dy>          absolute pan step
  reset                  restore fit/100%/centered
  maint                  maintenance — terminate mpv (desktop exposed)
  resume                 relaunch mpv → black
  kill                   SIGKILL mpv — monitor should relaunch to black
  stress [n]             n media transitions (default 100)
  record <file>          toggle is manual — see --record
  diag                   mpv + display diagnostics
  events [n]             last n lifecycle events
  env                    session env summary
  help                   this text
  exit                   quit
"""


def pick_assets(media_dir, a=None, b=None):
    files = sorted(Path(media_dir).glob("*"))
    vids = [f for f in files if f.suffix.lower()
            in (".mp4", ".mkv", ".webm", ".mov", ".avi")]
    return [a or (vids[0] if vids else None),
            b or (vids[1] if len(vids) > 1 else vids[0] if vids else None)]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--media-dir", default=".")
    ap.add_argument("--media-a", help="explicit path for 'a'")
    ap.add_argument("--media-b", help="explicit path for 'b'")
    ap.add_argument("--record", help="screen-record stress tests to file")
    ap.add_argument("--x11", action="store_true",
                    help="force X11 (enables _NET_CLIENT_LIST window tracking)")
    ap.add_argument("--no-monitor", action="store_true",
                    help="disable crash-relaunch monitor")
    args = ap.parse_args()

    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    if not env.get("WAYLAND_DISPLAY"):
        # SSH launch: discover the wayland socket like the runtime does
        import glob as g
        socks = sorted(g.glob("/run/user/*/wayland-*"))
        socks = [s for s in socks if not s.endswith(".lock")]
        if socks:
            env["XDG_RUNTIME_DIR"] = os.path.dirname(socks[0])
            env["WAYLAND_DISPLAY"] = os.path.basename(socks[0])

    bf = Path(tempfile.gettempdir()) / "mpv-poc-black.png"
    black_png(bf)
    print(f"black frame: {bf}")
    print(f"display: {probe_display(env)}")

    disp = MpvDisplay(env, bf, monitor=not args.no_monitor, x11=args.x11)
    try:
        disp.launch()
    except RuntimeError as e:
        sys.exit(f"mpv launch failed: {e}")
    if not args.no_monitor:
        disp.start_monitor()
    disp.black()
    print(f"mpv pid {disp.proc.pid} — window should be fullscreen black\n"
          f"socket {SOCK} · mpv log {LOG}")

    A, B = pick_assets(args.media_dir, args.media_a, args.media_b)
    print(f"asset A: {A}\nasset B: {B}")
    print(HELP)

    def resolve(tok):
        return {"a": A, "b": B}.get(tok.lower(), tok)

    try:
        while True:
            try:
                line = input("mpv-poc> ").strip()
            except EOFError:
                break
            if not line:
                continue
            parts = shlex.split(line)
            cmd, rest = parts[0].lower(), parts[1:]
            try:
                if cmd in ("a", "b"):
                    tgt = A if cmd == "a" else B
                    if not tgt:
                        print("no asset configured")
                    else:
                        disp.play(tgt)
                elif cmd == "play" and rest:
                    disp.play(resolve(rest[0]))
                elif cmd == "loop" and rest:
                    disp.play(resolve(rest[0]), loop=True)
                elif cmd == "hold" and rest:
                    disp.play(resolve(rest[0]))
                    disp.hold()
                elif cmd == "black":
                    disp.black()
                elif cmd == "idle":
                    disp.idle()
                elif cmd in ("fit", "fill", "stretch"):
                    disp.mode(cmd)
                elif cmd == "zoom+":
                    disp.zoom(0.1)
                elif cmd == "zoom-":
                    disp.zoom(-0.1)
                elif cmd == "zoom" and rest:
                    disp.zoom(absolute=float(rest[0]))
                elif cmd in ("left", "right", "up", "down"):
                    dx, dy = {"left": (-0.02, 0), "right": (0.02, 0),
                              "up": (0, -0.02), "down": (0, 0.02)}[cmd]
                    disp.pan(dx, dy)
                elif cmd == "pan" and len(rest) == 2:
                    disp.pan(float(rest[0]), float(rest[1]))
                elif cmd == "reset":
                    disp.reset_view()
                elif cmd == "maint":
                    disp.maintenance()
                    print("mpv terminated — desktop accessible")
                elif cmd == "resume":
                    disp.resume()
                elif cmd == "kill":
                    disp.kill()
                    print("SIGKILL sent — watch for relaunch→black")
                elif cmd == "stress":
                    n = int(rest[0]) if rest else 100
                    assets = [f for f in (A, B) if f]
                    if not assets:
                        print("no assets — pass --media-a/--media-b")
                    else:
                        res = stress_test(disp, assets, n=n,
                                          recorder=args.record)
                        print(json.dumps(res, indent=2, default=str))
                elif cmd == "diag":
                    print(json.dumps(disp.diag(), indent=2, default=str))
                elif cmd == "events":
                    n = int(rest[0]) if rest else 12
                    for t, name, d in disp.events[-n:]:
                        print(f"{time.strftime('%H:%M:%S', time.localtime(t))}"
                              f".{int(t*1000)%1000:03d} {name} {d}")
                elif cmd == "env":
                    print(json.dumps({k: env.get(k) for k in
                                      ("DISPLAY", "WAYLAND_DISPLAY",
                                       "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE")},
                                     indent=2))
                elif cmd == "help":
                    print(HELP)
                elif cmd in ("exit", "quit"):
                    break
                else:
                    print("unknown — 'help'")
            except Exception as e:
                print(f"error: {e}")
    except KeyboardInterrupt:
        pass
    finally:
        disp.shutdown()
        print("mpv terminated — bye")


if __name__ == "__main__":
    main()
