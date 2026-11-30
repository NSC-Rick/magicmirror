"""Pluggable media playback abstraction.

Backends:
  - LibVlcBackend : python-vlc bindings (best control: events, volume, loop)
  - CvlcBackend   : `cvlc` subprocess fallback (no python-vlc needed)
  - NullBackend   : headless dev/testing — logs and reports instant success

`auto` picks libvlc when importable, else cvlc when on PATH, else null.

Display-session note: the player process inherits `display_env` (e.g.
DISPLAY=:0 on X11; Wayland sessions need WAYLAND_DISPLAY + XDG_RUNTIME_DIR)
so playback lands on the real monitor, not a hidden session.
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

log = logging.getLogger("media_engine")

# 64x64 black PNG used to hold a black dormant frame on real displays.
_BLACK_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAQAAAAAYLlVAAAAD0lEQVR42mNk"
    "YPhfDwAChAI9jU77yAAAAABJRU5ErkJggg=="
)


class PlaybackHandle:
    """Track an in-flight playback; allows wait + cancel from other threads."""

    def __init__(self):
        self.done = threading.Event()
        self.started_at = time.time()
        self.error = None
        self._cancel = None

    def finish(self, error=None):
        self.error = error
        self.done.set()

    def wait(self, cancel_event=None, timeout=None):
        """Block until playback ends or cancel_event fires. Returns 'done'|'cancelled'|'timeout'."""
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

    def __init__(self, config):
        self.config = config
        self.volume = getattr(config, "volume", 60)

    @abstractmethod
    def play(self, path, loop=False, media_type=None) -> PlaybackHandle: ...
    @abstractmethod
    def stop(self): ...
    def set_volume(self, level):
        self.volume = max(0, min(100, int(level)))
    def show_black(self):
        self.stop()


# ---------------------------------------------------------------------------
# python-vlc backend
# ---------------------------------------------------------------------------

class LibVlcBackend(PlayerBackend):
    name = "libvlc"

    def __init__(self, config):
        super().__init__(config)
        import vlc  # noqa
        self._vlc = vlc
        args = ["--no-video-title-show", "--quiet"]
        if config.fullscreen:
            args.append("--fullscreen")
        self._inst = vlc.Instance(*args)
        self._player = self._inst.media_player_new()
        self._player.audio_set_volume(self.volume)
        self._handle = None
        self._env(config)

    def _env(self, config):
        for k, v in (config.display_env or {}).items():
            os.environ.setdefault(k, str(v))

    def play(self, path, loop=False, media_type=None):
        self.stop()
        handle = PlaybackHandle()
        media = self._inst.media_new(str(path))
        if loop:
            media.add_option("input-repeat=-1")
        self._player.set_media(media)
        self._player.play()
        self._handle = handle
        # Polling watcher is simpler and safer than libvlc event callbacks.
        def watch():
            while not handle.done.is_set():
                state = self._player.get_state()
                if state in (self._vlc.State.Ended, self._vlc.State.Error,
                             self._vlc.State.Stopped):
                    handle.finish()
                    return
                time.sleep(0.15)
        threading.Thread(target=watch, daemon=True).start()
        handle._cancel = lambda: self._player.stop()
        return handle

    def stop(self):
        try:
            self._player.stop()
        except Exception:
            pass
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()

    def set_volume(self, level):
        super().set_volume(level)
        try:
            self._player.audio_set_volume(self.volume)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# cvlc subprocess backend
# ---------------------------------------------------------------------------

class CvlcBackend(PlayerBackend):
    name = "cvlc"

    def __init__(self, config):
        super().__init__(config)
        self._proc = None
        self._handle = None

    def _env(self):
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (self.config.display_env or {}).items()})
        env.setdefault("DISPLAY", ":0")
        return env

    def play(self, path, loop=False, media_type=None):
        self.stop()
        handle = PlaybackHandle()
        vol = int(self.volume * 256 / 100)
        cmd = ["cvlc", "--play-and-exit", "--no-video-title-show", "--quiet",
               f"--volume={vol}"]
        if self.config.fullscreen:
            cmd.append("--fullscreen")
        if loop:
            cmd.append("--loop")
        if media_type == "audio":
            cmd += ["--vout", "dummy"] if "--vout" not in cmd else []
        cmd.append(str(path))
        try:
            self._proc = subprocess.Popen(
                cmd, env=self._env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            handle.finish(error=str(e))
            return handle
        self._handle = handle
        proc = self._proc

        def watch():
            proc.wait()
            if not handle.done.is_set():
                handle.finish(error=None if proc.returncode == 0
                              else f"cvlc exited {proc.returncode}")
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
        self._proc = None
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()


# ---------------------------------------------------------------------------
# Null backend (dev / CI / unit tests)
# ---------------------------------------------------------------------------

class NullBackend(PlayerBackend):
    name = "null"

    def __init__(self, config):
        super().__init__(config)
        self.current = None
        self._handle = None

    def play(self, path, loop=False, media_type=None):
        self.stop()
        handle = PlaybackHandle()
        self.current = str(path)
        self._handle = handle
        log.info("[null] play %s (loop=%s)", path, loop)

        def auto():
            time.sleep(1.0 if not loop else 3600)
            if not handle.done.is_set():
                handle.finish()
        threading.Thread(target=auto, daemon=True).start()
        handle._cancel = self.stop
        return handle

    def stop(self):
        self.current = None
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()


# ---------------------------------------------------------------------------
# MediaEngine
# ---------------------------------------------------------------------------

class MediaEngine:
    """Facade: owns the backend, the black dormant frame and the volume."""

    def __init__(self, config):
        self.config = config
        self.backend = self._select_backend(config)
        self.black_frame = Path(config.media_dir) / ".black.png"
        if not self.black_frame.exists():
            try:
                self.black_frame.write_bytes(base64.b64decode(_BLACK_PNG_B64))
            except OSError:
                pass
        self._current = None

    def _select_backend(self, config):
        want = config.player
        if want in ("auto", "libvlc"):
            try:
                return LibVlcBackend(config)
            except Exception as e:
                if want == "libvlc":
                    log.warning("libvlc unavailable: %s", e)
        if want in ("auto", "cvlc") and shutil.which("cvlc"):
            return CvlcBackend(config)
        if want == "cvlc":
            log.warning("cvlc not found; falling back to null backend")
        return NullBackend(config)

    def play(self, path, loop=False, media_type=None):
        self._current = str(path)
        return self.backend.play(path, loop=loop, media_type=media_type)

    def stop(self):
        self._current = None
        self.backend.stop()

    def black(self):
        """Hold a black frame on the display, or just stop if unsupported."""
        self._current = None
        self.backend.stop()
        if self.black_frame.exists() and self.backend.name != "null":
            try:
                self.backend.play(self.black_frame, loop=True)
            except Exception:
                pass

    def set_volume(self, level):
        self.backend.set_volume(level)

    @property
    def volume(self):
        return self.backend.volume

    @property
    def current(self):
        return self._current
