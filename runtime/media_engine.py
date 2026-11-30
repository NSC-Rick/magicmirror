"""Playback backends + persistent fullscreen surface + lifecycle tracking.

Backends:
  - LibVlcBackend : python-vlc — persistent fullscreen surface, real player
                    events, scaling/cropping control, volume. Preferred.
  - CvlcBackend   : `cvlc` subprocess — limited lifecycle (no position),
                    fit/stretch only, no offsets.
  - NullBackend   : headless dev/testing — full synthetic lifecycle.

The LibVLC backend keeps ONE media_player alive for the runtime's lifetime:
its video output window persists fullscreen between clips, so transitions
never expose the desktop. Dormant black is a looping black frame played on
the same surface. Maintenance mode releases the surface entirely.

Display-session note: the player inherits `display_env` (X11 DISPLAY or
Wayland WAYLAND_DISPLAY/XDG_RUNTIME_DIR) so the surface lands on the real
monitor. Cursor hiding uses VLC's --mouse-hide-timeout.
"""

import base64
import logging
import os
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path

from shared import constants as C
from . import display as dmod

log = logging.getLogger("media_engine")

# 64x64 black PNG used to hold a pure-black dormant frame.
_BLACK_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAQAAAAAYLlVAAAAD0lEQVR42mNk"
    "YPhfDwAChAI9jU77yAAAAABJRU5ErkJggg=="
)


class PlaybackTracker:
    """Live lifecycle view of the current (or last) playback."""

    def __init__(self, backend_name):
        self.backend = backend_name
        self.internal = False
        self.reset()

    def reset(self):
        self.generation = 0
        self.asset_id = None
        self.asset_name = None
        self.status = None  # PLAYBACK_STATUSES value or None
        self.position_ms = None
        self.duration_ms = None
        self.loop = False
        self.started_at = None
        self.last_error = None
        self.hw_accel = None  # None=unknown, True/False when detectable

    def snapshot(self):
        pct = None
        if self.duration_ms and self.position_ms is not None:
            pct = round(100 * self.position_ms / self.duration_ms, 1)
        return {
            "asset_id": self.asset_id,
            "asset_name": self.asset_name,
            "status": self.status,
            "position_ms": self.position_ms,
            "duration_ms": self.duration_ms,
            "percent_complete": pct,
            "loop": self.loop,
            "started_at": self.started_at,
            "last_error": self.last_error,
            "backend": self.backend,
            "hw_accel": self.hw_accel,
        }


class PlaybackHandle:
    """In-flight playback token: waitable and cancellable."""

    def __init__(self):
        self.done = threading.Event()
        self.started_at = time.time()
        self.error = None
        self._cancel = None

    def finish(self, error=None):
        self.error = error
        self.done.set()

    def wait(self, cancel_event=None, timeout=None):
        deadline = None if timeout is None else time.time() + timeout
        while not self.done.is_set():
            if cancel_event and cancel_event.is_set():
                if self._cancel:
                    self._cancel()
                return "cancelled"
            if deadline and time.time() > deadline:
                return "timeout"
            self.done.wait(0.1)
        return "done"


class PlayerBackend(ABC):
    name = "abstract"
    supports_offsets = False
    reports_position = False

    def __init__(self, config):
        self.config = config
        self.volume = getattr(config, "volume", 60)

    @abstractmethod
    def play(self, path, loop=False, media_type=None, meta=None) -> PlaybackHandle: ...
    @abstractmethod
    def stop(self): ...
    def release(self):
        """Drop the display surface entirely (maintenance mode)."""
        self.stop()
    def set_volume(self, level):
        self.volume = max(0, min(100, int(level)))
    def tracker_position(self):
        return None, None


# ---------------------------------------------------------------------------
# libvlc backend — persistent surface, full lifecycle
# ---------------------------------------------------------------------------

class LibVlcBackend(PlayerBackend):
    name = "libvlc"
    supports_offsets = True
    reports_position = True

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        import vlc
        self._vlc = vlc
        self._tracker = tracker
        self._display_cfg = display_cfg
        self._display_size = display_size  # dict(w,h) or None
        self._on_event = on_event  # (event_name, payload) callback
        args = ["--no-video-title-show", "--quiet"]
        if display_cfg.get("hide_cursor", True):
            args.append("--mouse-hide-timeout=500")
        self._inst = vlc.Instance(*args)
        self._player = self._inst.media_player_new()
        self._player.audio_set_volume(self.volume)
        self._fullscreen = bool(display_cfg.get("fullscreen", True))
        self._generation = 0
        self._handle = None
        self._attach_events()
        for k, v in (config.display_env or {}).items():
            os.environ.setdefault(k, str(v))

    # -- libvlc event wiring -------------------------------------------------

    def _attach_events(self):
        em = self._player.event_manager()
        vlc = self._vlc
        em.event_attach(vlc.EventType.MediaPlayerPlaying,
                        lambda e: self._evt("playing"))
        em.event_attach(vlc.EventType.MediaPlayerPaused,
                        lambda e: self._evt("paused"))
        em.event_attach(vlc.EventType.MediaPlayerStopped,
                        lambda e: self._evt("stopped"))
        em.event_attach(vlc.EventType.MediaPlayerEndReached,
                        lambda e: self._evt("ended"))
        em.event_attach(vlc.EventType.MediaPlayerEncounteredError,
                        lambda e: self._evt("error"))
        em.event_attach(vlc.EventType.MediaPlayerLengthChanged,
                        lambda e: self._evt("length", e.u.new_length))
        em.event_attach(vlc.EventType.MediaPlayerTimeChanged,
                        lambda e: self._evt("time", e.u.new_time))

    def _evt(self, name, value=None):
        t = self._tracker
        if t.internal:
            # internal frames (black surface) must not pollute lifecycle
            if name in ("stopped", "ended"):
                self._finish()
            elif name == "error":
                self._finish("internal frame error")
            return
        try:
            if name == "playing":
                t.status = C.PB_ACTIVE
                self._apply_geometry()
            elif name == "paused":
                t.status = C.PB_PAUSED
            elif name == "stopped":
                if t.status not in (C.PB_COMPLETED, C.PB_FAILED):
                    t.status = C.PB_STOPPED
                self._finish()
            elif name == "ended":
                t.status = C.PB_COMPLETED
                self._finish()
            elif name == "error":
                t.status = C.PB_FAILED
                t.last_error = "libvlc playback error"
                self._finish("libvlc playback error")
            elif name == "length":
                t.duration_ms = int(value) if value and value > 0 else None
            elif name == "time":
                t.position_ms = int(value)
        except Exception:
            pass
        try:
            self._on_event(name, t.snapshot())
        except Exception:
            pass

    def _finish(self, error=None):
        h = self._handle
        if h and not h.done.is_set():
            h.finish(error)

    # -- geometry ------------------------------------------------------------

    def _apply_geometry(self):
        """Apply scaling mode, character scale and offsets once video size
        is known (called on 'playing' and after config changes)."""
        cfg = self._display_cfg
        disp = self._display_size or {}
        dw, dh = disp.get("w"), disp.get("h")
        try:
            vw = self._player.video_get_size(0)[0]
            vh = self._player.video_get_size(0)[1]
        except Exception:
            vw = vh = 0
        f = dmod.compute_scale(cfg.get("scaling_mode", "fit"),
                               vw, vh, dw, dh,
                               cfg.get("scale_percent", 100))
        try:
            if cfg.get("scaling_mode") == "stretch" and dw and dh:
                self._player.video_set_aspect_ratio(f"{dw}:{dh}")
            else:
                self._player.video_set_aspect_ratio(None)
            if f:
                self._player.video_set_scale(f)
            else:
                self._player.video_set_scale(0)  # autoscale = fit
        except Exception as e:
            log.warning("geometry apply failed: %s", e)

    # -- surface --------------------------------------------------------------

    def _media_with_options(self, path, loop, meta):
        media = self._inst.media_new(str(path))
        if loop:
            media.add_option("input-repeat=-1")
        # Pixel offsets via croppadd (needs video dims from asset metadata)
        try:
            vw_meta = int(meta.get("width")) if meta else None
            vh_meta = int(meta.get("height")) if meta else None
        except (TypeError, ValueError):
            vw_meta = vh_meta = None
        if vw_meta and vh_meta:
            cfg = self._display_cfg
            disp = self._display_size or {}
            f = dmod.compute_scale(cfg.get("scaling_mode", "fit"),
                                   vw_meta, vh_meta,
                                   disp.get("w"), disp.get("h"),
                                   cfg.get("scale_percent", 100))
            pads = dmod.compute_padding(cfg.get("offset_x", 0),
                                        cfg.get("offset_y", 0), f)
            if any(pads.values()):
                flt = "croppadd{" + ",".join(
                    f"{k}={v}" for k, v in pads.items() if v) + "}"
                media.add_option(f":video-filter={flt}")
        return media

    def play(self, path, loop=False, media_type=None, meta=None):
        self.stop()
        t = self._tracker
        t.status = C.PB_STARTING
        t.position_ms = None
        t.duration_ms = None
        handle = PlaybackHandle()
        media = self._media_with_options(path, loop, meta)
        self._player.set_media(media)
        self._handle = handle
        self._player.play()
        if self._fullscreen:
            # apply on both old+new vout; harmless if already fullscreen
            try:
                self._player.set_fullscreen(True)
            except Exception:
                pass
        handle._cancel = lambda: self._player.stop()
        return handle

    def stop(self):
        try:
            self._player.stop()
        except Exception:
            pass
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()

    def release(self):
        """Release the video surface — window closes, desktop accessible."""
        self.stop()
        try:
            # Set a null media so the vout tears down fully.
            self._player.set_media(self._inst.media_new("fake:///dev/null"))
            self._player.stop()
        except Exception:
            pass

    def set_volume(self, level):
        super().set_volume(level)
        try:
            self._player.audio_set_volume(self.volume)
        except Exception:
            pass

    def tracker_position(self):
        try:
            return self._player.get_time(), self._player.get_length()
        except Exception:
            return None, None


# ---------------------------------------------------------------------------
# cvlc subprocess backend — fit/stretch only, limited lifecycle
# ---------------------------------------------------------------------------

class CvlcBackend(PlayerBackend):
    name = "cvlc"

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        self._tracker = tracker
        self._display_cfg = display_cfg
        self._on_event = on_event
        self._proc = None
        self._handle = None

    def _env(self):
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (self.config.display_env or {}).items()})
        env.setdefault("DISPLAY", ":0")
        return env

    def play(self, path, loop=False, media_type=None, meta=None):
        self.stop()
        self._tracker.status = C.PB_STARTING
        handle = PlaybackHandle()
        vol = int(self.volume * 256 / 100)
        cmd = ["cvlc", "--play-and-exit", "--no-video-title-show", "--quiet",
               f"--volume={vol}", "--mouse-hide-timeout=500"]
        if self._display_cfg.get("fullscreen", True):
            cmd.append("--fullscreen")
        mode = self._display_cfg.get("scaling_mode", "fit")
        if mode == "stretch":
            disp = self._display_size or {}
            if disp.get("w") and disp.get("h"):
                cmd.append(f"--aspect-ratio={disp['w']}:{disp['h']}")
        else:
            cmd.append("--autoscale")  # fit; fill unsupported on cvlc
        if loop:
            cmd.append("--loop")
        cmd.append(str(path))
        try:
            self._proc = subprocess.Popen(
                cmd, env=self._env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            self._tracker.status = C.PB_FAILED
            self._tracker.last_error = str(e)
            handle.finish(error=str(e))
            return handle
        self._handle = handle
        self._tracker.status = C.PB_ACTIVE
        proc = self._proc

        def watch():
            proc.wait()
            if not handle.done.is_set():
                ok = proc.returncode == 0
                self._tracker.status = (C.PB_COMPLETED if ok else C.PB_FAILED)
                if not ok:
                    self._tracker.last_error = f"cvlc exited {proc.returncode}"
                handle.finish(None if ok else f"cvlc exited {proc.returncode}")
                try:
                    self._on_event("ended", self._tracker.snapshot())
                except Exception:
                    pass
        threading.Thread(target=watch, daemon=True).start()
        handle._cancel = self.stop
        return handle

    def stop(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._tracker.status = C.PB_STOPPED
        self._proc = None
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()


# ---------------------------------------------------------------------------
# Null backend — full synthetic lifecycle for dev/tests
# ---------------------------------------------------------------------------

class NullBackend(PlayerBackend):
    name = "null"
    reports_position = True

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        self._tracker = tracker
        self._on_event = on_event
        self.current = None
        self._handle = None
        self._started = None
        self._duration_ms = 1000

    def play(self, path, loop=False, media_type=None, meta=None):
        self.stop()
        handle = PlaybackHandle()
        self.current = str(path)
        self._handle = handle
        self._started = time.time()
        self._duration_ms = int((meta or {}).get("duration_ms") or 1000)
        t = self._tracker
        t.status = C.PB_STARTING
        t.duration_ms = self._duration_ms
        t.position_ms = 0
        log.info("[null] play %s (loop=%s)", path, loop)
        t.status = C.PB_ACTIVE
        self._emit("playing")

        def auto():
            if not loop:
                time.sleep(self._duration_ms / 1000.0)
                if not handle.done.is_set():
                    t.status = C.PB_COMPLETED
                    handle.finish()
                    self._emit("ended")
            else:
                while not handle.done.is_set():
                    time.sleep(0.2)
        threading.Thread(target=auto, daemon=True).start()
        handle._cancel = self.stop
        return handle

    def _emit(self, name):
        try:
            self._on_event(name, self._tracker.snapshot())
        except Exception:
            pass

    def stop(self):
        self.current = None
        if self._tracker.status == C.PB_ACTIVE:
            self._tracker.status = C.PB_STOPPED
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()

    def tracker_position(self):
        if self._tracker.status != C.PB_ACTIVE or not self._started:
            return None, None
        pos = int((time.time() - self._started) * 1000)
        return min(pos, self._duration_ms), self._duration_ms


# ---------------------------------------------------------------------------
# MediaEngine — facade: backend + surface + display config + lifecycle
# ---------------------------------------------------------------------------

class MediaEngine:
    def __init__(self, config, on_event=None):
        self.config = config
        self.display_cfg, problems = dmod.validate_display_config(
            getattr(config, "display", {}) or {})
        if problems:
            log.warning("display config problems: %s", problems)
        self.display_size = self._detect_display_size(config)
        self.tracker = PlaybackTracker(backend_name="pending")
        self._on_event_cb = on_event
        self.backend = self._select_backend(config)
        self.tracker.backend = self.backend.name
        self.black_frame = Path(config.media_dir) / ".black.png"
        if not self.black_frame.exists():
            try:
                self.black_frame.write_bytes(base64.b64decode(_BLACK_PNG_B64))
            except OSError:
                pass
        self._current = None
        self._play_lock = threading.Lock()
        self._surface_released = False
        self._generation = 0

    # -- setup ---------------------------------------------------------------

    def _select_backend(self, config):
        want = config.player
        args = (config, self.tracker, self.display_cfg,
                self.display_size, self._on_event)
        if want in ("auto", "libvlc"):
            try:
                return LibVlcBackend(*args)
            except Exception as e:
                if want == "libvlc":
                    log.warning("libvlc unavailable: %s", e)
        if want in ("auto", "cvlc") and shutil.which("cvlc"):
            return CvlcBackend(*args)
        if want == "cvlc":
            log.warning("cvlc not found; falling back to null backend")
        return NullBackend(*args)

    def _detect_display_size(self, config):
        """Configured display resolution wins; else probe; else None."""
        disp_cfg = getattr(config, "display", {}) or {}
        res = disp_cfg.get("resolution") or getattr(config, "resolution", None)
        if res:
            try:
                w, h = str(res).lower().replace(" ", "").split("x")
                return {"w": int(w), "h": int(h), "source": "configured"}
            except (ValueError, AttributeError):
                pass
        from . import diagnostics
        probed = diagnostics.probe_display()
        if probed.get("width") and probed.get("height"):
            return {"w": probed["width"], "h": probed["height"],
                    "source": "detected"}
        return None

    def _on_event(self, name, snapshot):
        if self.tracker.internal:
            return  # black/internal frames never emit lifecycle events
        if self._on_event_cb:
            self._on_event_cb(name, snapshot)

    # -- display configuration ---------------------------------------------------

    def set_display_config(self, cfg):
        new_cfg, problems = dmod.validate_display_config({**self.display_cfg, **(cfg or {})})
        self.display_cfg = new_cfg
        disp = (cfg or {}).get("resolution")
        if disp:
            try:
                w, h = str(disp).lower().split("x")
                self.display_size = {"w": int(w), "h": int(h), "source": "configured"}
            except (ValueError, AttributeError):
                problems.append("resolution must be like 600x1024")
        if self.backend.name == "libvlc" and self.tracker.status == C.PB_ACTIVE:
            self.backend._apply_geometry()
        return problems

    # -- playback ----------------------------------------------------------------

    def play(self, path, loop=False, media_type=None, asset_id=None,
             asset_name=None, meta=None):
        """Serialized playback entry — a playlock + generation counter keeps
        rapid successive commands from interleaving tracker updates."""
        with self._play_lock:
            self._generation += 1
            self._surface_released = False
            t = self.tracker
            t.asset_id = asset_id
            t.asset_name = asset_name or os.path.basename(str(path))
            t.status = C.PB_RECEIVED
            t.last_error = None
            t.loop = bool(loop)
            t.started_at = time.time()
            t.status = C.PB_VALIDATED
            self._current = str(path)
            t.internal = False
            handle = self.backend.play(path, loop=loop,
                                       media_type=media_type, meta=meta)
            if t.status in (C.PB_RECEIVED, C.PB_VALIDATED):
                t.status = C.PB_STARTING
            return handle

    def stop(self):
        with self._play_lock:
            self._current = None
            self.backend.stop()
            if self.tracker.status not in (C.PB_FAILED, C.PB_COMPLETED):
                self.tracker.status = C.PB_STOPPED

    def black(self):
        """Dormant black — persistent surface holds a pure black frame."""
        with self._play_lock:
            self._current = None
            self.tracker.asset_id = None
            self.tracker.asset_name = None
            if self.black_frame.exists():
                t = self.tracker
                t.internal = True
                self.backend.play(self.black_frame, loop=True,
                                  media_type="image")
                # internal frame: surface active, lifecycle reports "stopped"
                t.status = C.PB_STOPPED
                t.position_ms = None
                t.duration_ms = None
            else:
                self.backend.stop()
                self.tracker.status = C.PB_STOPPED

    def release_surface(self):
        """Maintenance mode — drop the video surface so the desktop shows."""
        with self._play_lock:
            self._current = None
            self._surface_released = True
            self.backend.release()
            self.tracker.status = C.PB_STOPPED

    def set_volume(self, level):
        self.backend.set_volume(level)

    @property
    def volume(self):
        return self.backend.volume

    @property
    def current(self):
        return self._current

    def playback_status(self):
        pos, dur = self.backend.tracker_position()
        if pos is not None:
            self.tracker.position_ms = pos
        if dur and dur > 0:
            self.tracker.duration_ms = dur
        return self.tracker.snapshot()
