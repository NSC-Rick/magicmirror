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

import itertools
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path

from shared import constants as C
from . import audio_mixer as _am
from . import display as dmod
from . import owned_procs as _procs

log = logging.getLogger("media_engine")

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
               ".tif", ".tiff"}
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".opus"}


def _png_dims(path):
    """IHDR dims for PNG sources — works even when asset meta was never
    probed (no ffprobe at upload)."""
    try:
        if str(path).lower().endswith(".png"):
            ok, info = dmod.validate_png(Path(path).read_bytes())
            if ok and info.get("width") and info.get("height"):
                return int(info["width"]), int(info["height"])
    except Exception:
        pass
    return 0, 0


def _source_dims(path, meta):
    """(w, h, source) for canvas math — asset meta wins, then a
    runtime-side ffprobe (covers assets uploaded before Studio had
    ffprobe — a v0.6.3 'no visible movement' cause), then PNG IHDR.
    The vout's dims are deliberately NOT used at play time: the vout
    still reports the PREVIOUS clip's size then."""
    try:
        vw = int(meta.get("width") or 0) if meta else 0
        vh = int(meta.get("height") or 0) if meta else 0
    except (TypeError, ValueError):
        vw = vh = 0
    if vw and vh:
        return vw, vh, "meta"
    vw, vh = dmod.ffprobe_dims(path)
    if vw and vh:
        return vw, vh, "ffprobe"
    vw, vh = _png_dims(path)
    if vw and vh:
        return vw, vh, "ihdr"
    return 0, 0, "none"


def canvas_bake_plan(display_cfg, display_size, canvas_dir, path, meta,
                     media_type):
    """Bake plan {"spec","dst","src","is_image","content_rect","dim_src"}
    or {"skipped": reason} or None (bake not needed/not configured)."""
    cfg = display_cfg
    if cfg.get("positioning_mode", "filter") != "bake":
        return None
    ox, oy = cfg.get("offset_x", 0), cfg.get("offset_y", 0)
    mode = cfg.get("scaling_mode", "fit")
    pct = cfg.get("scale_percent", 100)
    if not (ox or oy or pct != 100 or mode != "fit"):
        return None
    vw, vh, src = _source_dims(path, meta)
    if not (vw and vh):
        return {"skipped": "video dimensions unknown"}
    disp = display_size or {}
    spec = dmod.canvas_bake_spec(mode, vw, vh, disp.get("w"),
                                 disp.get("h"), pct, ox, oy)
    if not spec:
        return {"skipped": "display dimensions unknown"}
    is_image = (media_type == "image")
    ext = ".png" if is_image else ".mp4"
    key = dmod.bake_cache_key(path, spec, mode, pct, ox, oy)
    return {"spec": spec, "dst": canvas_dir / f"{key}{ext}",
            "src": str(path), "is_image": is_image, "dim_src": src,
            "content_rect": [spec["x"], spec["y"], spec["sw"], spec["sh"]]}


def run_bake_sync(plan, timeout=300):
    """Synchronous bake for subprocess-style backends. Returns
    (ok, error_or_None)."""
    dst = plan["dst"]
    if dst.exists():
        return True, None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, str(e)
    args = dmod.bake_ffmpeg_args(plan["src"], dst, plan["spec"],
                                 is_image=plan["is_image"])
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "ffmpeg bake timed out"
    except OSError as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or "ffmpeg failed").strip()[-400:]
    return True, None


def infer_media_type(path, meta=None):
    """MM-011: media_type must never silently default. Explicit argument
    wins (handled by callers), then asset meta, then file extension.
    Callers (animation engine, sequence engine, API path plays) routinely
    omit media_type — without inference, image assets never received
    image-duration=-1 and expired after VLC's ~10s image demux default."""
    meta = meta or {}
    for key in ("media_type", "asset_type", "kind"):
        mt = meta.get(key)
        if mt in ("image", "video", "audio"):
            return mt
    ext = os.path.splitext(str(path))[1].lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _AUDIO_EXTS:
        return "audio"
    return None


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
        self.category = None   # media category for Control Center displays
        self.status = None  # PLAYBACK_STATUSES value or None
        self.position_ms = None
        self.duration_ms = None
        self.loop = False
        self.on_complete = None  # "black" | "hold" | "loop"
        self.loop_iterations = 0
        self.dialogue = False    # declared dialogue flag (cue meta)
        self.playback_mode = None
        self.generation = 0
        self.player_session = None
        self.item_index = None
        self.started_at = None
        self.last_error = None
        self.exec_id = None   # owning directed-experience exec, if any
        self.hw_accel = None  # None=unknown, True/False when detectable
        self.vout_mapped = False  # True only after a real frame mapped —
                                 # distinguishes "active" from "on screen"
        # presentation-timing observability (long-uptime AV-sync watch):
        # monotonic stamps for the Playing event and the first mapped
        # vout frame — playing→vout drift over uptime is a sync suspect
        self.played_at = None      # mono stamp, verified Playing
        self.vout_at = None        # mono stamp, first mapped frame
        self.requested_mono = None # mono stamp, play() request
        # Audio truth (defect #005): commissioned device the media path
        # pinned + the playing clip's real audio-track count — silence
        # is diagnosable, not assumed.
        self.audio_output = None  # {requested, resolved, aout, applied}
        self.audio_tracks = None  # int once probed on 'vout'

    def snapshot(self):
        pct = None
        if self.duration_ms and self.position_ms is not None:
            pct = round(100 * self.position_ms / self.duration_ms, 1)
        return {
            "asset_id": self.asset_id,
            "asset_name": self.asset_name,
            "category": self.category,
            "status": self.status,
            "position_ms": self.position_ms,
            "duration_ms": self.duration_ms,
            "percent_complete": pct,
            "loop": self.loop,
            "loop_iterations": self.loop_iterations,
            "playback_mode": self.playback_mode,
            "dialogue": self.dialogue,
            "on_complete": self.on_complete,
            "generation": self.generation,
            "player_session": self.player_session,
            "item_index": self.item_index,
            "started_at": self.started_at,
            "last_error": self.last_error,
            "exec_id": self.exec_id,
            "backend": self.backend,
            "hw_accel": self.hw_accel,
            "vout_mapped": self.vout_mapped,
            "playing_to_vout_ms": (
                None if self.played_at is None or self.vout_at is None
                else round((self.vout_at - self.played_at) * 1e3, 1)),
            "request_to_playing_ms": (
                None if self.requested_mono is None or
                self.played_at is None else
                round((self.played_at - self.requested_mono) * 1e3, 1)),
            "audio_output": self.audio_output,
            "audio_tracks": self.audio_tracks,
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
    supports_hold_frame = False  # retains last frame after clip end
    _underlay_enabled = True

    def __init__(self, config):
        self.config = config
        self.volume = getattr(config, "volume", 60)

    last_geometry = None

    @abstractmethod
    def play(self, path, loop=False, media_type=None, meta=None) -> PlaybackHandle: ...
    @abstractmethod
    def stop(self): ...
    def play_list(self, specs):
        """Queued in-vout sequential advance — only the LibVlc backend
        implements the mechanism; other backends honestly degrade to a
        single play of the first item."""
        if not specs:
            return None
        return self.play(specs[0]["path"],
                         media_type=specs[0].get("media_type"))
    def item_index(self):
        return -1
    def set_paused(self, paused):
        """Queued-transition video hold — LibVlc backend only."""
    def release(self):
        """Drop the display surface entirely (maintenance mode)."""
        self.stop()
    def reapply_geometry(self):
        """Re-read display config into the renderer (no-op for backends
        that only read config at play time)."""
    def reapply_offsets(self, position_ms):
        return False
    def warm_players(self, path):
        """Optional boot warm-up hook — multi-player backends decode a
        throwaway frame per slot so the first real play isn't cold."""
    # Persistent black underlay — a fullscreen black surface owned by the
    # Runtime that lives for its whole lifetime, sitting UNDER the content
    # vout. libvlc destroys the video window on every stop(), so every
    # transition (clip→idle, clip→clip, error) had a window-less gap that
    # exposed the desktop. The underlay fills those gaps with black.
    def set_underlay_source(self, path):
        """Register the black frame used to build the underlay surface."""
    def ensure_underlay(self):
        """Create the underlay surface if enabled and absent (idempotent)."""
    def drop_underlay(self):
        """Destroy the underlay surface (maintenance / fullscreen-off)."""
    def set_volume(self, level):
        self.volume = max(0, min(100, int(level)))
    def tracker_position(self):
        return None, None


# ---------------------------------------------------------------------------
# libvlc backend — persistent surface, full lifecycle
# ---------------------------------------------------------------------------

def _executor_self_terminate(cmd, grace_s):
    """Hard-cap termination armed at fatal declaration — fires even
    when the recovery path itself wedged (the rc.9 defect: a blocked
    callback meant os._exit was never armed). os._exit bypasses
    atexit/locks/native teardown; supervised restart does the rest."""
    try:
        log.critical("executor fatal grace (%.0fs) expired — "
                     "os._exit(70) for supervised restart ('%s')",
                     grace_s, cmd)
    finally:
        os._exit(70)


class _VlcExecutor:
    """The ONLY thread allowed to make content-player libVLC calls
    (v0.6.10). HTTP, director, timer and audio threads submit command
    closures; a bounded priority queue keeps a wedged native call from
    accumulating blocked request threads — submissions are rejected
    honestly when the queue is full, and a watchdog reports stalls in
    status instead of letting them pile up silently.

    A blocked libvlc call CANNOT be cancelled from Python — the executor
    wedges, the queue fills, callers get an immediate failure, and the
    watchdog surfaces the stall. Past `fatal_s` the wedge is declared
    UNRECOVERABLE: termination is armed FIRST (hard `fatal_grace_s`
    cap → os._exit), then `on_fatal` fires for best-effort bookkeeping
    — process-level supervision (systemd restart) is the only cure.
    """


    PRIO_CONTROL = 0     # stop/release/swap/abort-path preempt queued plays
    PRIO_NORMAL = 1      # plays, volume, fullscreen, geometry

    def __init__(self, maxsize=64, stall_s=8.0, fatal_s=None,
                 on_stall=None, on_fatal=None, fatal_grace_s=10.0):
        self._q = queue.PriorityQueue(maxsize=maxsize)
        self._seq = itertools.count()
        self._in_flight = None           # (cmd_name, monotonic_ts)
        self._stall_s = stall_s
        self._fatal_s = fatal_s
        # Hard cap between fatal declaration and unconditional
        # os._exit — the recovery callback gets this window for
        # bookkeeping; if it wedges (the rc.9 defect) termination
        # still happens.
        self._fatal_grace_s = fatal_grace_s
        self._on_stall = on_stall
        self._on_fatal = on_fatal
        self._stall_reported = False
        self._fatal = False
        self._fatal_cmd = None
        threading.Thread(target=self._run, daemon=True,
                         name="media-vlc-executor").start()
        threading.Thread(target=self._watchdog, daemon=True,
                         name="media-vlc-watchdog").start()

    def submit(self, name, fn, priority=PRIO_NORMAL):
        try:
            self._q.put_nowait((priority, next(self._seq), name, fn))
            return True
        except queue.Full:
            log.error("vlc executor queue full — rejected '%s'", name)
            return False

    def _run(self):
        while True:
            _pri, _seq, name, fn = self._q.get()
            self._in_flight = (name, time.monotonic())
            try:
                fn()
            except Exception as e:
                log.warning("vlc executor: '%s' failed: %s", name, e)
            finally:
                self._in_flight = None
                self._q.task_done()

    def _watchdog(self):
        while True:
            f = self._in_flight
            age = (time.monotonic() - f[1]) if f else 0.0
            stalled = bool(f and age > self._stall_s)
            if stalled and not self._stall_reported:
                self._stall_reported = True
                log.error("vlc executor STALLED in '%s' — a native libvlc "
                          "call is not returning; playback control is "
                          "degraded until it unwedges", f[0])
                if self._on_stall:
                    try:
                        self._on_stall(f[0])
                    except Exception:
                        pass
            if (self._fatal_s and f and not self._fatal
                    and age > self._fatal_s):
                self._fatal = True
                self._fatal_cmd = f[0]
                log.critical("vlc executor FATAL: '%s' blocked >%.0fs — "
                             "unrecoverable in-process; %s",
                             f[0], self._fatal_s,
                             f"terminating in {self._fatal_grace_s:.0f}s"
                             " unless recovery exits sooner"
                             if self._fatal_grace_s else
                             "termination delegated to recovery")
                # ARM TERMINATION FIRST — unconditional and independent
                # of every callback, lock, file write and native call
                # below it (rc.9 defect #003: the fatal bookkeeping
                # path itself blocked → os._exit was never armed →
                # supervision could never restart the process).
                if self._fatal_grace_s:
                    threading.Timer(
                        self._fatal_grace_s,
                        _executor_self_terminate,
                        args=(f[0], self._fatal_grace_s)).start()
                if self._on_fatal:
                    try:
                        self._on_fatal(f[0])
                    except Exception:
                        log.exception("executor fatal callback failed "
                                      "— termination already armed")
            elif not stalled:
                self._stall_reported = False
            time.sleep(1.0)

    def state(self):
        f = self._in_flight
        return {"queue_depth": self._q.qsize(),
                "in_flight": f[0] if f else None,
                "in_flight_ms":
                    round((time.monotonic() - f[1]) * 1000) if f else 0,
                "stalled": bool(
                    f and time.monotonic() - f[1] > self._stall_s),
                "fatal": self._fatal,
                "fatal_cmd": self._fatal_cmd}

    def wait_idle(self, timeout=5.0):
        """Test helper — block until the queue drains. Never used on
        request paths (bounded submissions only)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._q.empty() and self._in_flight is None:
                return True
            time.sleep(0.01)
        return False


class LibVlcBackend(PlayerBackend):
    name = "libvlc"
    supports_offsets = True
    reports_position = True

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        import vlc
        self._vlc = vlc
        self._tracker = tracker
        self._display_cfg = display_cfg    # SHARED dict — engine mutates in place
        self._display_size = display_size  # SHARED dict (or None)
        self._on_event = on_event  # (event_name, payload) callback
        # VIDEO-ONLY playback (PoC B2 — commissioned): embedded clip
        # audio is NOT decoded by this player — it is predecoded by
        # ffmpeg into the unified mixer (runtime/audio_mixer.py). Every
        # concurrent libVLC aout route was proven silent on the
        # commissioned hardware; --no-audio removes that entire failure
        # surface (no aout, no EBUSY, no amem callback losses).
        acfg = getattr(config, "audio", {}) or {}
        self._audio_apply = {
            "requested": acfg.get("output_device"),
            "resolved": acfg.get("resolved_output_device"),
            "aout": "unified-mixer",
            "applied": True,
            "error": None,
            "method": "predecoded",
            "failures": 0}
        tracker.audio_output = self._audio_apply  # shared — mutations
                                                  # reach the snapshot
        # --verbose=1 (not --quiet): warnings/errors must reach the
        # journal; 'silent with no diagnostics' was invisible before.
        args = ["--no-video-title-show", "--verbose=1", "--no-audio"]
        # av-sync compensation hold state — the first-frame pause that
        # lets predecoded audio catch up (armed by AvLink on 'playing').
        self._comp_holding = False
        self._comp_timer = None
        # end-hold CLOCK arm — position events are coarse and can lag
        # decode (POSITION_EVENT_SLACK_MS); the 450ms position window
        # misses whenever no TimeChanged tick lands inside it (R0351
        # intermittent black flashes). The timer backstops the event
        # path with file-truth duration + a wall-clock anchor.
        self._end_hold_timer = None
        if display_cfg.get("hide_cursor", True):
            args.append("--mouse-hide-timeout=500")
        self._inst = vlc.Instance(*args)
        self._player = None
        self._handle = None
        self._last_play = None             # (path, loop, media_type, meta)
        self._geometry_pending = False
        self._last_filter = None           # video-filter spec on last play
        self._offsets_skipped = None       # why offsets couldn't apply
        self._baked = None                 # (W,H) when content is a baked canvas
        self._bake_proc = None             # in-flight ffmpeg subprocess
        self._canvas_dir = Path(
            getattr(config, "media_dir", ".")) / ".canvas"
        # Persistent black underlay (see PlayerBackend.set_underlay_source).
        self._u_inst = None
        self._u_player = None
        self._underlay_path = None
        self._underlay_enabled = bool(
            display_cfg.get("persistent_underlay", True))
        self.last_geometry = None          # observability: last applied calc
        # libvlc 3.0 invokes media_player event callbacks ON the emitting
        # (input/vout) thread. _evt must never block — _on_event fans out
        # to handle_event (director._lock), events.log, and end-of-media
        # black transitions, any of which can wait on locks. If a runtime
        # thread holds director._lock while blocked in media_player_stop()
        # waiting for THIS input thread, that is a circular deadlock —
        # the v0.6.7 physical freeze (Santa frame stuck, no
        # playback_completed, snapshot() HTTP timeout). Callbacks enqueue;
        # a dispatcher thread delivers them — libvlc threads never block.
        self._evt_q = queue.Queue()
        self._evt_thread = threading.Thread(
            target=self._drain_events, daemon=True,
            name="media-engine-events")
        self._evt_thread.start()
        # Unified-media-list transitions (PoC C architecture): ALL content
        # plays through ONE media_list_player wrapping ONE internal
        # media_player — a single vout for the process lifetime. A media
        # change is an item advance inside the list, so the video window
        # is never torn down between clips: no black/underlay exposure
        # at the seam (the proven mechanism), for BOTH queued sequential
        # advances and dynamic cuts (play() = append + next()).
        self._mlp = None             # media_list_player (executor-owned)
        self._mp = None              # its internal media_player
        self._player = None          # compat alias (= _mp)
        self._list = None            # live media_list
        self._mrls = []              # mrl per item — position ↔ TransSeq
        self._item_pos = 0           # live item index — PROVEN by
                                     # get_media() mrl identity (exec +
                                     # verified next_item), never
                                     # event-counted
        self._next_queued = False    # a follow item exists → auto-advance
        # No supersession ledgers: native terminal events are advisory
        # candidates verified against observable player state on the
        # executor — correctness provably never depends on counting.
        # Lifecycle ownership — item-generation epoch bumped on every
        # play/stop/advance so executor work and synthesized events can
        # prove they still belong to the LIVE item before acting.
        self._play_serial = 0
        # Which generation's control op last OWNED the player's
        # observable state (set on the executor once _exec_play /
        # _exec_play_list / _stop_current commits the native calls). A
        # terminal notification tagged with a newer serial but observed
        # before that serial's exec ran cannot be load-bearing — the
        # player still provably shows the outgoing generation's media.
        self._exec_serial = 0
        self._last_drain = 0.0          # event-drain progress heartbeat
        self._item_played_at = 0.0      # 'playing' timestamp — the
                                        # 'ended'/position impossibility
                                        # checks' elapsed anchor
        self._item_start_ms = 0         # live item's seek offset — the
                                        # position bound's base
        self._list_starts = []          # per-item start_ms, indexed by
                                        # _item_pos
        self._seen_item_events = set()  # first 'time' after each item
                                     # change is libvlc position
                                     # carryover from the OUTGOING
                                     # item — drop it
        self._dur_hint = None        # (item_index, probed_ms) — the
        self._dur_hint_ms = None     # container's own duration for the
                                     # LIVE item; validates 'length'
        self._holding = False        # end-of-clip frame held for next play
        self._geom_pending_timer = False  # single-flight geometry apply
        self._underlay_wanted = False
        self._warm_src = None        # boot warm-up media (black frame)
        self._warming = False        # warm-up in flight; events filtered
        self._warm_logged = False    # timing report emitted
        self._warm_t0 = None         # monotonic — cold/warm trace metric
        self._armed_media = False    # the live list has real content
        self._player_session = 0     # rebuilt MLP/vout identity
        self._exec_fatal = False     # unrecoverable executor deadlock
        self._warm_disabled = False  # set when warm-up is the stall
                                     # trigger (recovery bookkeeping)
        # THE executor — the only thread allowed to touch content players.
        for k, v in (config.display_env or {}).items():
            os.environ.setdefault(k, str(v))
        mcfg = getattr(config, "media", {}) or {}
        self._exec = _VlcExecutor(
            fatal_s=float(mcfg.get("executor_fatal_s", 25.0)),
            fatal_grace_s=float(
                mcfg.get("executor_term_grace_s", 10.0)),
            on_stall=self._on_executor_stall,
            on_fatal=self._on_executor_fatal)
        self._exec.submit("init_players", self._ensure_mlp)

    def _on_executor_stall(self, cmd):
        self._on_event("executor_stall",
                       {"command": cmd, "backend": self.name})

    def _on_executor_fatal(self, cmd):
        """The executor has been blocked inside a native call past the
        fatal bound — it will NEVER return. Honest status + event; the
        Runtime (see main._on_player_event) decides recovery."""
        self._exec_fatal = True
        t = self._tracker
        t.status = C.PB_STALLED
        t.last_error = f"media executor deadlocked in '{cmd}'"
        self._finish(t.last_error)
        self._on_event("executor_fatal",
                       {"command": cmd, "backend": self.name})

    # -- player lifecycle ------------------------------------------------------

    def _ensure_mlp(self):
        """EXECUTOR-SIDE: create the media_list_player on demand. After
        release() (maintenance) it is gone and must be rebuilt — this
        also rebuilds its video window on the display session."""
        if self._mlp is not None:
            return self._mlp
        self._mlp = self._inst.media_list_player_new()
        self._mp = self._mlp.get_media_player()
        self._player_session += 1
        self._tracker.player_session = self._player_session
        # --no-audio instance: no aout exists to pin or set volume on —
        # clip loudness lives on the mixer's predecoded source.
        self._player = self._mp
        self._attach_events(self._mp)
        try:
            em = self._mlp.event_manager()
            em.event_attach(
                self._vlc.EventType.MediaListPlayerNextItemSet,
                lambda e: self._evt("next_item"))
        except Exception:
            pass
        log.info("libvlc media_list_player created (single vout)")
        return self._mlp

    def _set_playback_mode(self, loop):
        """EXECUTOR-SIDE: libVLC's MLP owns repeat — per-media
        input-repeat is not honoured reliably under the list player
        (the R0053 freeze). Set it only after play/advance is armed:
        older libvlc builds can refuse play when 'repeat' is pre-set."""
        setter = getattr(self._mlp, "set_playback_mode", None)
        modes = getattr(getattr(self, "_vlc", None),
                        "PlaybackMode", None)
        if setter is None or modes is None:
            return
        mode = getattr(modes, "repeat" if loop else "default", None)
        if mode is None:
            return
        try:
            setter(mode)
            self._tracker.playback_mode = "repeat" if loop else "default"
        except Exception as e:
            log.warning("playback mode set failed (loop=%s): %s",
                        loop, e)

    def hold_start(self, ms):
        """PoC-B2 video-ahead AV compensation — freeze the just-started
        video for `ms` while already-flowing predecoded audio catches
        up to the presentation point (calibrated per hardware, 250 ms
        on the commissioned Pi). Two bounded executor ops around a
        Timer — the single native-call owner is never blocked."""
        ms = int(ms)
        if ms <= 0 or self._tracker.internal or self._exec_fatal:
            return
        self._comp_holding = True

        def _pause():
            try:
                if self._mp is not None:
                    self._mp.set_pause(1)
            except Exception:
                pass

        def _resume():
            self._comp_holding = False
            try:
                if self._mp is not None:
                    self._mp.set_pause(0)
            except Exception:
                pass

        self._exec.submit("av_hold", _pause, _VlcExecutor.PRIO_CONTROL)
        self._comp_timer = threading.Timer(
            ms / 1000.0,
            lambda: self._exec.submit("av_hold_release", _resume,
                                      _VlcExecutor.PRIO_CONTROL))
        self._comp_timer.daemon = True
        self._comp_timer.start()
        log.info("av-sync hold armed: %dms", ms)

    def _cancel_comp_hold(self):
        if self._comp_timer:
            self._comp_timer.cancel()
            self._comp_timer = None
        self._comp_holding = False

    # -- libvlc event wiring -------------------------------------------------

    def _attach_events(self, player):
        em = player.event_manager()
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
        em.event_attach(vlc.EventType.MediaPlayerVout,
                        lambda e: self._evt("vout"))

    # -- observable-state lifecycle model (PoC C truth) ----------------
    #
    # Native notifications are ADVISORY. libvlc's MediaPlayer events
    # carry no item identity, their multiplicity per supersession varies
    # (paused-at-EOF emits EndReached AND Stopped; a mid-item cut emits
    # only Stopped), and delivery races control calls. Counting them was
    # the recurring kill. The commissioned PoC C never subscribed to
    # lifecycle events at all — it proved item/state by OBSERVING the
    # player (get_media/get_state/get_time on a poll loop).
    #
    # Production mirrors that architecture:
    #   _evt          — ingest only: tag + queue, zero mutations
    #   _drain_events — single mutation/fan-out thread; serial gate;
    #                   routes verdict candidates to the executor and
    #                   runs the bounded reconcile tick on idle
    #   _verify       — EXECUTOR-SIDE observable-state check (the only
    #                   native-call owner): a candidate applies only if
    #                   get_state/get_media agree it describes the live
    #                   item
    #   _apply        — the sole lifecycle-mutation point
    #   _reconcile    — PoC-C poll: synthesizes the same verdicts when a
    #                   notification never arrives, so missing events
    #                   can delay a transition by at most the cadence

    def _evt(self, name, value=None):
        """libvlc event callback — runs on libvlc's own threads and must
        NEVER block. Advisory ingest only: tag the generation context
        and queue; nothing here mutates lifecycle state."""
        if self._warming:
            # boot warm-up cycle — warm events never touch the tracker or
            # the downstream event queue; the player stops on first proof
            # it can map a frame.
            if name in ("playing", "vout", "error"):
                self._exec.submit("warm_stop", self._warm_stop,
                                  _VlcExecutor.PRIO_CONTROL)
            if name in ("stopped", "ended", "error"):
                self._warming = False
            return
        try:
            self._evt_q.put_nowait(
                ("evt", name, value,
                 getattr(self, "_play_serial", 0), self._item_pos))
        except Exception:
            pass

    def _drain_events(self):
        """Single lifecycle-mutation + fan-out thread. Dead-generation
        candidates are dropped by their serial tag (never by event
        counting); live candidates are verified against observable
        player state on the executor before they may mutate anything.
        On idle the bounded reconcile tick (PoC-C polling) recovers any
        notification libvlc never sent."""
        while True:
            try:
                item = self._evt_q.get(timeout=0.4)
            except queue.Empty:
                self._last_drain = time.monotonic()
                self._reconcile_tick()
                continue
            self._last_drain = time.monotonic()   # progress heartbeat
            kind, name, value, serial, idx = item
            try:
                if serial != getattr(self, "_play_serial", 0):
                    log.info("dropping superseded-generation %s "
                             "(serial=%s live=%s)", name, serial,
                             getattr(self, "_play_serial", None))
                    continue
                if kind == "apply" or self._tracker.internal:
                    # verified candidates — and internal surfaces (black
                    # frame, test pattern): their notifications are
                    # self-owned by the internal flag, skip the verify
                    # hop (their 'stopped' can never survive a state
                    # check once a real play owns the list).
                    if self._apply(name, value, idx) is not False:
                        self._on_event(name, self._tracker.snapshot())
                elif name in ("time", "length"):
                    self._apply_evidence(name, value)
                    if name == "time":
                        self._maybe_hold()
                    self._on_event(name, self._tracker.snapshot())
                else:
                    # name/serial must bind NOW — a bare closure sees the
                    # NEXT dequeued item's values (event bursts around a
                    # transition were cross-verifying: a 'paused' verify
                    # could run as 'next_item' and emit a second verdict)
                    self._exec.submit(
                        f"verify_{name}",
                        lambda n=name, s=serial: self._verify(n, s))
            except Exception:
                pass

    def _reconcile_tick(self):
        """Drain-thread idle hook — submits the bounded poll only while
        observable playback state matters."""
        t = self._tracker
        if (t.internal or self._exec_fatal or not self._armed_media
                or t.status not in (C.PB_STARTING, C.PB_ACTIVE,
                                    C.PB_PAUSED)):
            return
        self._exec.submit("reconcile", self._reconcile,
                          _VlcExecutor.PRIO_CONTROL)

    def _media_index(self):
        """EXECUTOR-SIDE: the live item's index, proven by the player's
        current media — PoC C's _item_index(). Never event-counted."""
        try:
            media = self._mp.get_media() if self._mp else None
            mrl = media.get_mrl() if media else None
            if mrl:
                base = mrl.rsplit("/", 1)[-1]
                for i, m in enumerate(self._mrls):
                    if m == mrl or m.endswith(base):
                        return i
        except Exception:
            pass
        return -1

    def _verify(self, name, serial):
        """EXECUTOR-SIDE: judge one advisory notification against the
        player's observable state. A terminal notification that predates
        a live Playing state can never be load-bearing; a claimed
        transition the player contradicts is superseded-item residue.
        Executor serialization guarantees the observation follows any
        queued control op, so verdicts see post-advance truth."""
        if serial != getattr(self, "_play_serial", 0):
            return
        try:
            st_mp = self._mp.get_state() if self._mp else None
            st_mlp = self._mlp.get_state() if self._mlp else None
        except Exception:
            return
        idx = self._media_index()
        S = self._vlc.State
        last = len(self._mrls) - 1
        # Identity: for TERMINAL verdicts the player's current media must
        # BE the tracked item — a stale 'stopped'/'ended' tagged with the
        # incoming serial can otherwise verify against the outgoing
        # sequence's terminal state in the window before exec_play loads
        # the new media. ('playing'/'vout'/'paused' only claim the live
        # surface, so state truth alone suffices — a delayed 'playing'
        # while get_media already proves the new item must not drop, or
        # the arm/on_playing path would stall.)
        identity = idx >= 0 and idx == self._item_pos
        # Generation ownership of the observable state: a terminal
        # verdict is admissible only if the player's state was produced
        # by THIS serial's control op. A stale 'stopped'/'ended' tagged
        # with the incoming serial can otherwise verify against the
        # outgoing sequence's terminal state in the attach→exec window
        # (the farewell-cue skip on the Pi). The stop path clears _mrls,
        # so 'stopped' accepts empty-list identity too.
        gen_owned = serial == getattr(self, "_exec_serial", 0)
        # R0073: 'playing'/'vout'/'paused' also carry an identity claim —
        # during a loop→replacement the outgoing item's own Playing
        # state satisfies st_mp while the WRONG native item is live;
        # admitting it releases gated incoming audio ~8s early and
        # mislabels the tracker. idx<0 = unprovable → state-only
        # (no evidence of wrongness), provable-wrong is dropped and
        # the reconcile net re-arms once native catches up.
        ident_ok = idx < 0 or idx == self._item_pos
        if name == "playing":
            ok = st_mp == S.Playing and ident_ok
        elif name == "vout":
            ok = st_mp in (S.Playing, S.Paused) and ident_ok
        elif name == "paused":
            ok = st_mp == S.Paused and ident_ok
        elif name == "stopped":
            # Only a SEQUENCE-level stop is load-bearing — item stops
            # inside a live list never flip the MLP's own state.
            ok = (gen_owned and st_mlp in (S.Stopped, S.Ended)
                  and (identity or not self._mrls))
        elif name == "ended":
            ok = gen_owned and st_mp == S.Ended and identity \
                and idx == last
        elif name == "error":
            ok = gen_owned and st_mp == S.Error and identity
        elif name == "next_item":
            # never regressive — a stale announce landing behind the
            # optimistic claim would clobber _item_pos back onto the
            # outgoing item and reopen the identity gate to its events.
            # Same-item announces stay admissible: under repeat they
            # are the loop-boundary evidence _apply counts.
            ok = idx >= self._item_pos
        else:
            ok = False
        if ok:
            self._evt_q.put(("apply", name, None, serial, idx))
        else:
            log.info("unverified %s dropped (mp=%s mlp=%s idx=%s)",
                     name, st_mp, st_mlp, idx)

    def _reconcile(self):
        """EXECUTOR-SIDE bounded observable-state poll — the PoC C loop
        shrunk to a stall-recovery net. When a notification never
        arrives, reconcile emits the same verified verdict the event
        would have: a missed 'playing' can stall a scene by at most the
        poll cadence, never forever."""
        serial = self._play_serial
        if not self._armed_media:
            return
        try:
            st_mp = self._mp.get_state() if self._mp else None
            st_mlp = self._mlp.get_state() if self._mlp else None
        except Exception:
            return
        idx = self._media_index()
        t = self._tracker
        S = self._vlc.State
        ident_ok = idx < 0 or idx == self._item_pos
        if idx >= 0 and idx != self._item_pos:
            # outgoing item observably still live while the tracker
            # expects the incoming one — count the window and emit an
            # actionable diagnostic past the bound instead of silently
            # absorbing it (R0073 repeat-replay evidence)
            since = getattr(self, "_mismatch_since", 0.0)
            if not since:
                self._mismatch_since = time.monotonic()
            elif time.monotonic() - since > 1.5:
                self._mismatch_since = time.monotonic()   # re-arm —
                snap = dict(t.snapshot())                 # rate-limit
                snap.update({"expected_item": self._item_pos,
                             "observed_item": idx,
                             "mismatch_ms": int(
                                 (time.monotonic() - since) * 1000)})
                self._on_event("identity_mismatch", snap)
        else:
            self._mismatch_since = 0.0
        if idx > self._item_pos and t.status != C.PB_STARTING:
            self._evt_q.put(("apply", "next_item", None, serial, idx))
        if t.status == C.PB_STARTING and st_mp == S.Playing and \
                ident_ok:
            self._evt_q.put(("apply", "playing", None, serial, idx))
        elif t.status == C.PB_ACTIVE:
            if st_mp == S.Paused and ident_ok and not (
                    self._holding or self._comp_holding):
                self._evt_q.put(("apply", "paused", None, serial, idx))
            elif st_mlp in (S.Stopped, S.Ended) and \
                    st_mp in (S.Stopped, S.Ended) and \
                    idx == self._item_pos:
                self._evt_q.put(
                    ("apply",
                     "ended" if st_mp == S.Ended else "stopped",
                     None, serial, idx))

    def _queue_loop_restart(self):
        """A looping item observably reached a terminal state — restart
        the SAME list item on the executor. Bumping the item epoch first
        retires the trailing stopped/ended notifications libvlc emits at
        the boundary; they can never kill the next iteration."""
        self._play_serial = getattr(self, "_play_serial", 0) + 1
        serial = self._play_serial

        def _do():
            if (serial != getattr(self, "_play_serial", 0)
                    or not self._tracker.loop
                    or self._list is None or self._mlp is None
                    or not (0 <= self._item_pos < len(self._mrls))):
                return
            self._set_playback_mode(True)
            ok = -1
            try:
                play_at = getattr(self._mlp, "play_item_at_index", None)
                if play_at:
                    ok = play_at(self._item_pos)
            except Exception:
                ok = -1
            if ok < 0:
                try:
                    if self._mp is not None:
                        self._mp.set_time(0)
                        self._mp.play()
                        ok = 0
                except Exception:
                    ok = -1
            if ok < 0:
                try:
                    ok = self._mlp.play() or 0
                except Exception:
                    ok = -1
            # The restart op owns observable state from here even if the
            # native call failed — a later error/stopped verdict reports
            # the failure honestly instead of silently completing.
            self._exec_serial = serial
            self._seen_item_events = set()
            self._item_played_at = 0.0
            log.info("loop restart item=%d serial=%d rc=%s",
                     self._item_pos, serial, ok)

        self._exec.submit("loop_restart", _do, _VlcExecutor.PRIO_CONTROL)

    def _loop_boundary(self, reason, idx, restart):
        """Record one loop turn without completing the owning play."""
        t = self._tracker
        t.loop_iterations = int(t.loop_iterations or 0) + 1
        t.item_index = idx
        t.position_ms = None
        self._seen_item_events = set()
        self._item_played_at = 0.0
        if restart:
            t.status = C.PB_STARTING
            self._queue_loop_restart()
        log.info("loop boundary %d via %s", t.loop_iterations, reason)
        self._on_event("loop_boundary", t.snapshot())

    def _apply(self, name, value, idx):
        """The sole lifecycle-mutation point — DRAIN thread, verified
        candidates only. Identity resets on a verified item change;
        terminal states absorb their own class (a verified 'stopped'
        after 'completed' is the natural end-of-list stop, not news)."""
        t = self._tracker
        if t.internal:
            # internal frames (black surface, test pattern): keep the
            # lifecycle clean AND reset view state so stale calibration
            # can't distort the system surfaces.
            if name in ("playing", "vout"):
                self._schedule_geometry(internal=True)
            elif name in ("stopped", "ended"):
                self._finish()
            elif name == "error":
                self._finish("internal frame error")
                log.warning("internal surface playback error")
            return
        if name == "playing":
            t.status = C.PB_ACTIVE
            self._item_played_at = time.monotonic()
            if t.played_at is None:
                t.played_at = self._item_played_at
            self._schedule_geometry()
            self._schedule_end_hold()
        elif name == "vout":
            t.vout_mapped = True   # first frame actually mapped —
                                   # the on-screen truth bit
            if t.vout_at is None:
                t.vout_at = time.monotonic()
            log.info("first frame mapped %dms into play",
                     int((time.time() - (t.started_at or
                                         time.time())) * 1000))
            self._schedule_geometry()
        elif name == "paused":
            if not self._holding and not self._comp_holding:
                # an end-hold or av-sync-hold pause is not an
                # operator pause — status stays ACTIVE
                t.status = C.PB_PAUSED
        elif name in ("stopped", "ended") and t.loop and \
                t.status in (C.PB_STARTING, C.PB_ACTIVE, C.PB_PAUSED):
            # libVLC terminal notifications at a repeat boundary are
            # lifecycle evidence, not completion. Restart is a bounded
            # fallback for builds where PlaybackMode.repeat is inert;
            # a real stop() bumps the serial or pre-marks STOPPED.
            self._loop_boundary(name, idx, restart=True)
            return False
        elif name == "stopped":
            if t.status not in (C.PB_COMPLETED, C.PB_FAILED):
                t.status = C.PB_STOPPED
            self._finish()
        elif name == "ended":
            if self._item_pos < len(self._mrls) - 1:
                # Mid-list item end — the MLP is advancing to a queued
                # item inside the same vout, not completing the play;
                # the director's lifecycle must not see COMPLETED and
                # the event must not reach _on_event as "ended".
                log.debug("item %d/%d ended — advancing in-list",
                          self._item_pos + 1, len(self._mrls))
                return
            t.status = C.PB_COMPLETED
            self._finish()
        elif name == "error":
            t.status = C.PB_FAILED
            t.last_error = "libvlc playback error"
            self._finish("libvlc playback error")
        elif name == "next_item":
            if t.loop and idx == self._item_pos and \
                    t.status == C.PB_ACTIVE:
                # Repeat-current can re-announce the same item. This is
                # a boundary, not a queued advance, and must not run the
                # AvLink next-item ownership path.
                self._loop_boundary(name, idx, restart=False)
                return False
            if idx < self._item_pos:
                # a regressive announce can never be an advance — the
                # outgoing item's residue must not move the tracked
                # item backwards (identity gate integrity)
                log.info("regressive next_item dropped "
                         "(idx=%s pos=%s)", idx, self._item_pos)
                return False
            # Verified item change (get_media mrl match) inside the one
            # vout — _item_pos is PROVEN, never event-counted. Cached
            # position/duration now belong to the previous item; the
            # container-probed duration keyed to this index survives.
            self._item_pos = idx
            t.item_index = idx
            self._seen_item_events = set()
            t.position_ms = None
            t.duration_ms = None
            self._item_played_at = 0.0
            ls = getattr(self, "_list_starts", None) or []
            self._item_start_ms = (ls[idx] if 0 <= idx < len(ls) else 0)
            h = getattr(self, "_dur_hint", None)
            if h and h[0] == idx and h[1]:
                self._dur_hint_ms = h[1]
                t.duration_ms = h[1]
            else:
                self._dur_hint_ms = None

    def _apply_evidence(self, name, value):
        """Per-item EVIDENCE writes (position/duration) — identity-owned
        by the probe-hint and the physical impossibility bound, applied
        on the drain thread. These fields inform _maybe_hold and status
        reads; they never emit lifecycle verdicts themselves."""
        t = self._tracker
        seen = getattr(self, "_seen_item_events", None)
        if seen is None:
            seen = self._seen_item_events = set()
        try:
            if name == "length":
                dur = int(value) if value and value > 0 else None
                hint = getattr(self, "_dur_hint_ms", None)
                if dur is not None and hint is not None \
                        and abs(dur - hint) > 500:
                    # Deviates from the container's probed duration — a
                    # carryover from the superseded item, not this
                    # media's length (the file itself is the identity).
                    log.info("dropping stale length %sms "
                             "(probe=%sms)", dur, hint)
                    return
                if dur is not None:
                    t.duration_ms = dur
                    self._schedule_end_hold()
            elif name == "time":
                pos = int(value)
                if name not in seen:
                    # libvlc's first TimeChanged for a new item reports
                    # the OLD item's position — a stale write here made
                    # _maybe_hold fire on a healthy mid-play clip (the
                    # Gate B1 multi-scene kill).
                    seen.add(name)
                    log.debug("dropping first %s post-change "
                              "(value=%s)", name, value)
                    return
                played = getattr(self, "_item_played_at", 0.0)
                if not played:
                    # A position with no 'playing' for THIS item — the
                    # clock is still reporting the outgoing item.
                    log.debug("dropping pre-playing position %sms",
                              pos)
                    return
                base = getattr(self, "_item_start_ms", 0) or 0
                elapsed = (time.monotonic() - played) * 1000.0
                if pos - base > elapsed + C.POSITION_EVENT_SLACK_MS:
                    # The live item cannot have reached `pos` in
                    # `elapsed` ms of playback — outgoing-item clock
                    # residue, not this item's position (ownership by
                    # physical impossibility; the Scene-2 kill was a
                    # 7491ms residue landing 251ms after arm).
                    log.info("dropping stale position %sms "
                             "(elapsed %.0fms, start=%sms)",
                             pos, elapsed, base)
                    return
                prev = t.position_ms
                if (t.loop and t.status == C.PB_ACTIVE
                        and prev is not None
                        and pos + C.POSITION_EVENT_SLACK_MS < prev):
                    # Native repeat restarts the input without a useful
                    # terminal event; a proven position rewind is the
                    # boundary signal. Count it once by clearing
                    # position state, and never complete the cue.
                    self._loop_boundary("position_rewind",
                                        self._item_pos, restart=False)
                    return
                t.position_ms = pos
                if self._geometry_pending:
                    self._schedule_geometry()
        except Exception:
            pass

    def _arm_hold(self, serial, note):
        """The shared end-hold pause — EXECUTOR-side only, serial-owned:
        a hold queued under a superseded generation must never pause
        the new item nor emit its end events. Both arming paths
        (position tick, clock timer) funnel here."""
        if getattr(self, "_play_serial", 0) != serial:
            self._holding = False
            log.info("end-hold dropped — item superseded "
                     "before pause landed")
            return
        t = self._tracker
        p = self._mp
        if p is None or t.status != C.PB_ACTIVE:
            self._holding = False
            return
        try:
            p.set_pause(1)
        except Exception:
            self._holding = False
            return
        t.status = C.PB_COMPLETED
        self._finish()
        log.info("holding final frame %dms before end "
                 "(seamless transition window, %s)",
                 (t.duration_ms or 0) - (t.position_ms or 0), note)
        # 'ended' goes back through the event queue as a pre-verified
        # apply — the tracker already reads COMPLETED, so downstream
        # semantics (cue completion, playback_completed, deferred
        # black) are identical to a natural end. The serial tag makes
        # it item-owned: if it drains after a play superseded this
        # item, the drain drops it instead of killing the fresh
        # attach.
        try:
            self._evt_q.put_nowait(
                ("apply", "ended", None, serial, self._item_pos))
        except Exception:
            pass

    def _maybe_hold(self):
        """End-of-clip frame hold — queues a pause just before EOF so the
        vout keeps the final frame on screen. The director/engine then
        have MEDIA_END_HOLD_S to issue the next play, which swaps a fresh
        player in over the held frame: no black gap. set_pause is a native
        call — it runs on the EXECUTOR thread (single owner), never on
        the libvlc event thread or the dispatcher."""
        t = self._tracker
        if (self._holding or self._comp_holding or t.internal or t.loop
                or not self._seamless()
                or self._item_pos < len(self._mrls) - 1
                or t.status != C.PB_ACTIVE
                or not t.duration_ms or t.position_ms is None):
            return
        remaining = t.duration_ms - t.position_ms
        if not (0 < remaining <= C.MEDIA_END_HOLD_EARLY_MS):
            return
        serial = self._play_serial    # captured at submit — a queued
        self._holding = True          # hold that executes under a NEW
        self._exec.submit(
            "hold", lambda: self._arm_hold(
                serial, "position window"))

    def _schedule_end_hold(self):
        """Clock-armed end-hold — the position-event window alone misses
        clips whose TimeChanged ticks never land in the last
        MEDIA_END_HOLD_EARLY_MS (the R0351 intermittent black flashes:
        natural end → vout destroyed → underlay exposed ~600ms).

        Anchors: container duration (probe hint / libvlc length — file
        truth, not event truth) + the item's own played_at. The timer
        re-enters through the executor's _timed_hold probe, which
        defers to fresh position evidence when it contradicts the clock
        (a pause the wall clock cannot see). Serial-tagged: a stale
        timer can never arm a hold on a superseded item."""
        self._cancel_end_hold_timer()
        t = self._tracker
        dur = t.duration_ms or getattr(self, "_dur_hint_ms", None)
        if (not dur or not self._item_played_at
                or t.loop or t.internal or not self._seamless()
                or self._item_pos < len(self._mrls) - 1):
            return
        serial = getattr(self, "_play_serial", 0)
        at = (self._item_played_at
              + (dur - (self._item_start_ms or 0)
                 - C.MEDIA_END_HOLD_EARLY_MS) / 1000.0)
        delay = at - time.monotonic()
        if delay <= 0:
            # the window is already open (late duration land, resumed
            # item) — probe NOW through the same gated path rather than
            # hoping a position tick lands first
            self._exec.submit(
                "hold_tick", lambda: self._timed_hold(serial))
            return
        tm = threading.Timer(
            delay, lambda: self._exec.submit(
                "hold_tick", lambda: self._timed_hold(serial)))
        tm.daemon = True
        self._end_hold_timer = tm
        tm.start()

    def _cancel_end_hold_timer(self):
        tm = getattr(self, "_end_hold_timer", None)
        self._end_hold_timer = None
        if tm is not None:
            try:
                tm.cancel()
            except Exception:
                pass

    def _timed_hold(self, serial, retries=2):
        """Executor-side scheduled hold probe (clock-armed backstop).

        Defers to position truth: a FRESH position still reporting a
        comfortable margin means playback is behind the wall clock
        (pauses the clock can't see — comp-hold, operator) → re-arm
        bounded rather than freeze early. With positions absent or
        already in-window, delegate to the shared arm path."""
        if serial != getattr(self, "_play_serial", 0):
            return                  # superseded — never touch new item
        t = self._tracker
        if (self._holding or self._comp_holding or t.internal or t.loop
                or t.status != C.PB_ACTIVE or not t.duration_ms):
            return
        pos = t.position_ms
        if pos is not None:
            margin = t.duration_ms - pos
            if margin > C.MEDIA_END_HOLD_EARLY_MS:
                # clock ran ahead OR is early (pause drift the wall
                # clock can't see) — the MARGIN is the truth: re-probe
                # when it closes. Bounded by retries — a stale position
                # yields to the position-event path rather than
                # resubmitting forever.
                if retries > 0:
                    tm = threading.Timer(
                        max(0.05,
                            (margin - C.MEDIA_END_HOLD_EARLY_MS)
                            / 1000.0),
                        lambda: self._exec.submit(
                            "hold_tick", lambda: self._timed_hold(
                                serial, retries - 1)))
                    tm.daemon = True
                    self._end_hold_timer = tm
                    tm.start()
                return
        # In-window by clock (or positions absent): the shared path
        # re-checks the position window, then arms.
        had_positions = pos is not None
        self._maybe_hold()
        if self._holding or had_positions:
            return
        # No position evidence at all (tick-less stream) — arm on the
        # clock estimate alone; the duration is file truth. Already on
        # the executor: _arm_hold directly (its serial check owns the
        # supersede gate).
        log.info("end-hold clock-armed — no position tick "
                 "in the %dms window", C.MEDIA_END_HOLD_EARLY_MS)
        self._holding = True
        self._arm_hold(serial, "clock armed")

    # -- boot player warm-up --------------------------------------------------
    #
    # With the persistent underlay serving the dormant black surface, the
    # CONTENT players never decode or map a window before the first real
    # clip — so the first scene transition of a run pays the full cold
    # codec/vout-init cost inside the handoff window (the cold-run black
    # flash; runs 2+ are warm from prior plays). warm_players() decodes
    # the black frame once per slot at boot — under the underlay, so it's
    # invisible — moving that cost out of the first execution entirely.

    def warm_players(self, path):
        """Queue a boot warm-up decode on every content slot. Executor-
        side only; warm cycles never touch the playback tracker."""
        if not path or self._warm_disabled:
            if self._warm_disabled:
                log.warning("player warm-up skipped — disabled by "
                            "media-recovery bookkeeping")
            return
        self._warm_src = str(path)
        self._exec.submit("warm_players", self._warm_players_now)

    def _warm_players_now(self):
        """EXECUTOR-SIDE warm cycle — plays the black frame on the
        content player; stops on first mapped frame (or sweep)."""
        self._warm_t0 = time.monotonic()
        if self._armed_media or self._warming:
            return
        self._ensure_mlp()
        try:
            media = self._inst.media_new(self._warm_src)
            media.add_option("image-duration=-1")
            ml = self._inst.media_list_new()
            ml.add_media(media)
            self._list = ml
            self._mrls = [media.get_mrl()]
            self._item_pos = 0
            self._mlp.set_media_list(ml)
            self._warming = True
            self._mlp.play()
        except Exception as e:
            self._warming = False
            log.warning("player warm-up failed: %s", e)
        if self._warming:
            t = threading.Timer(8.0, self._warm_sweep)
            t.daemon = True
            t.start()

    def _warm_stop(self):
        """EXECUTOR-SIDE: the warm media proved it can map a frame —
        stop it. First 'playing'/'vout' also reports the cold-boot warm
        cost, the metric cold vs warm commissioning traces compare."""
        if not self._warming:
            return                    # real media armed meanwhile —
                                      # stopping now would kill a play
        if self._warm_t0 is not None and not self._warm_logged:
            self._warm_logged = True
            log.info("player warm-up: vout mapped in %dms",
                     int((time.monotonic() - self._warm_t0) * 1000))
        if self._mlp is not None:
            self._stop_current()

    def _warm_sweep(self):
        """Failsafe — warm media that never mapped a frame within 8s is
        stopped anyway; membership clears as its stopped event lands."""
        if not self._warming:
            return
        log.info("player warm-up sweep: vout never mapped")
        self._exec.submit("warm_stop", self._warm_stop,
                          _VlcExecutor.PRIO_CONTROL)

    def _finish(self, error=None):
        h = self._handle
        if h and not h.done.is_set():
            h.finish(error)

    # -- geometry ------------------------------------------------------------
    #
    # Geometry is applied off the libvlc event thread (python-vlc docs warn
    # against calling back into libvlc from callbacks) and retried until the
    # vout reports real video dimensions — 'playing' can fire before they
    # are known, which was a silent no-op before.

    def _schedule_geometry(self, internal=False):
        self._geometry_pending = not internal
        # Single-flight, executor-side: geometry application does native
        # vout calls that can block — never on caller threads, never
        # let pending applies pile up.
        if self._geom_pending_timer:
            return
        self._geom_pending_timer = True
        self._exec.submit("geometry", self._apply_geometry_guarded)

    def _apply_geometry_guarded(self):
        self._geom_pending_timer = False
        try:
            self._apply_geometry_now()
        except Exception:
            pass

    def _video_size(self):
        """Original (unpadded) video dims. Asset metadata wins when present
        (croppadd inflates the vout-reported size); vout is the fallback."""
        meta = (self._last_play or (None, None, None, {}))[3] or {}
        try:
            mw, mh = int(meta.get("width") or 0), int(meta.get("height") or 0)
        except (TypeError, ValueError):
            mw = mh = 0
        if mw and mh:
            return mw, mh, "meta"
        try:
            w, h = self._player.video_get_size(0)
        except Exception:
            w = h = 0
        if w and h:
            return w, h, "vout"
        return 0, 0, "none"

    def _apply_geometry_now(self):
        if self._player is None:
            return
        cfg = self._display_cfg
        disp = self._display_size or {}
        dw, dh = disp.get("w"), disp.get("h")
        vw, vh, dim_src = self._video_size()
        internal = self._tracker.internal
        geom = dmod.render_geometry(
            "fit" if internal else cfg.get("scaling_mode", "fit"),
            vw, vh, dw, dh,
            100 if internal else cfg.get("scale_percent", 100),
            0 if internal else cfg.get("offset_x", 0),
            0 if internal else cfg.get("offset_y", 0))
        if self._baked:
            # Baked canvas: the file itself is display-resolution with the
            # content already positioned — autoscale maps it 1:1. Applying
            # the ORIGINAL clip's scale/offsets here would double-transform.
            try:
                self._player.video_set_aspect_ratio(None)
                self._player.video_set_scale(0)
                applied = True
            except Exception as e:
                applied = False
                log.warning("geometry apply failed: %s", e)
            self.last_geometry = {
                "positioning": "bake", "canvas": list(self._baked),
                "video": list(self._baked), "display": [dw, dh],
                "dim_source": "bake", "backend_ok": applied,
                "internal": internal,
                "offset_requested": [
                    cfg.get("offset_x", 0), cfg.get("offset_y", 0)],
                "filter": None, "offsets_skipped": self._offsets_skipped}
            self._geometry_pending = False
            log.info("geometry applied (baked canvas): %s",
                     self.last_geometry)
            return
        try:
            if geom["aspect"]:
                self._player.video_set_aspect_ratio(geom["aspect"])
            else:
                self._player.video_set_aspect_ratio(None)
            self._player.video_set_scale(geom["scale"] or 0)
            applied = True
        except Exception as e:
            applied = False
            log.warning("geometry apply failed: %s", e)
        geom.update({"video": [vw, vh], "display": [dw, dh],
                     "dim_source": dim_src, "backend_ok": applied,
                     "internal": internal,
                     "positioning": "filter" if self._last_filter else None,
                     "offset_requested": [
                         cfg.get("offset_x", 0), cfg.get("offset_y", 0)],
                     "filter": self._last_filter,
                     "offsets_skipped": self._offsets_skipped})
        self.last_geometry = geom
        if applied and dim_src != "none":
            self._geometry_pending = False
        log.info("geometry applied: %s", geom)

    def _seamless(self):
        """End-of-clip hold window — whether the final frame is held
        (MEDIA_END_HOLD_S) for a follow-up play to advance over with
        zero black exposure. Default ON — the held frame is part of the
        commissioned transition mechanism (director response window);
        the flag remains as the operator escape hatch. The single-vout
        list advance itself is unconditional."""
        return bool(self._display_cfg.get("seamless_transitions", True))

    def reapply_geometry(self):
        """Called by MediaEngine when display config changes."""
        self._schedule_geometry(internal=self._tracker.internal)
        # fullscreen can change live too — the underlay follows it (a
        # fullscreen underlay would cover a deliberately windowed player).
        # The player call goes through the dispatcher — set_fullscreen is
        # a native call that can block on a held/transitioning input.
        fs = bool(self._display_cfg.get("fullscreen", True))
        def _do():
            p = self._player
            if p is not None:
                try:
                    p.set_fullscreen(fs)
                except Exception:
                    pass
            if fs:
                self._ensure_underlay_now()
            else:
                self._drop_underlay_now()
        self._exec.submit("fullscreen", _do)

    def reapply_offsets(self, position_ms):
        """Offsets live in media options (croppadd) — they can only change
        by restarting playback. We restart at the current position so the
        change is near-live; returns True if a restart happened."""
        if not self._last_play:
            return False
        path, loop, media_type, meta = self._last_play
        log.info("replaying %s at %dms to apply offsets", path,
                 position_ms or 0)
        self.play(path, loop=loop, media_type=media_type, meta=meta,
                  start_ms=position_ms)
        return True

    # -- persistent black underlay ------------------------------------------
    #
    # libvlc tears down its video window on every stop(), leaving a gap where
    # the desktop shows. A second media_player on its own Instance plays the
    # looping black frame fullscreen for the runtime's lifetime — it maps
    # once, before any content window, so every content vout maps/unmaps
    # above it. Transitions then expose black, never the desktop. The
    # fullscreen underlay also keeps the compositor's fullscreen layer
    # occupied, so panels/taskbars don't resurface mid-transition.

    def set_underlay_source(self, path):
        self._underlay_path = str(path) if path else None

    @property
    def supports_underlay_black(self):
        """The persistent black underlay can serve as the dormant black
        surface — stopping content exposes pure black without any
        media cycle on the content players."""
        return self._underlay_enabled and bool(self._underlay_path)

    def ensure_underlay(self):
        """Queue underlay creation — the actual libvlc calls run on the
        executor thread. CONTROL priority so it orders ahead of the
        content stop in black() transitions."""
        self._underlay_wanted = True
        self._exec.submit("ensure_underlay", self._ensure_underlay_now,
                          _VlcExecutor.PRIO_CONTROL)

    def drop_underlay(self):
        self._underlay_wanted = False
        self._exec.submit("drop_underlay", self._drop_underlay_now,
                          _VlcExecutor.PRIO_CONTROL)

    def _ensure_underlay_now(self):
        """EXECUTOR-SIDE underlay creation."""
        if (not self._underlay_wanted or not self._underlay_enabled
                or self._u_player is not None or not self._underlay_path):
            return
        if not self._display_cfg.get("fullscreen", True):
            return  # windowed mode — a fullscreen underlay would cover it
        try:
            inst = self._vlc.Instance(
                "--no-video-title-show", "--quiet", "--no-audio")
            player = inst.media_player_new()
            media = inst.media_new(self._underlay_path)
            media.add_option("image-duration=-1")
            media.add_option("input-repeat=-1")
            player.set_media(media)
            player.play()
            try:
                player.set_fullscreen(True)
            except Exception:
                pass
            self._u_inst, self._u_player = inst, player
            log.info("black underlay surface active")
        except Exception as e:
            log.warning("black underlay unavailable: %s", e)
            self._u_inst = self._u_player = None

    def _drop_underlay_now(self):
        """EXECUTOR-SIDE underlay release."""
        p, self._u_player, self._u_inst = self._u_player, None, None
        if p is None:
            return
        try:
            p.stop()
        except Exception:
            pass
        try:
            p.release()
        except Exception:
            pass
        log.info("black underlay surface dropped")

    # -- surface --------------------------------------------------------------

    def _media_spec(self, path, loop, meta, start_ms=None,
                    media_type=None, _skip_positioning=False):
        """Pure-python playback plan — computes media options + positioning
        decisions with NO libvlc calls (safe on request/director threads).
        The spec is executed later on the executor thread."""
        options = []
        if loop:
            options.append("input-repeat=-1")
        if media_type == "image":
            # VLC's image demuxer defaults to ~10s per image; -1 = hold.
            options.append("image-duration=-1")
        if start_ms:
            options.append(f"start-time={max(0, start_ms) / 1000.0}")
        spec = {"path": str(path), "options": options,
                "start_ms": start_ms or 0, "loop": bool(loop)}
        cfg = self._display_cfg
        ox, oy = cfg.get("offset_x", 0), cfg.get("offset_y", 0)
        # Internal frames (black surface, test pattern) never carry
        # calibration — skip positioning work for them entirely.
        if self._tracker.internal or _skip_positioning:
            return spec, None
        if cfg.get("positioning_mode", "filter") == "bake":
            plan = canvas_bake_plan(cfg, self._display_size,
                                    self._canvas_dir, path, meta,
                                    media_type)
            if plan and "skipped" not in plan:
                return spec, plan
            if plan:
                self._offsets_skipped = (
                    f"{plan['skipped']} — offsets not applied")
                log.warning("offsets (%s,%s) skipped: %s",
                            ox, oy, self._offsets_skipped)
            return spec, None
        need = (ox or oy or cfg.get("scale_percent", 100) != 100
                or cfg.get("scaling_mode", "fit") != "fit")
        if not need:
            return spec, None
        vw, vh, src = self._source_dims(path, meta)
        if not (vw and vh):
            # Honest diagnostics: calibration requested but inapplicable.
            self._offsets_skipped = (
                "video dimensions unknown — offsets not applied")
            log.warning("offsets (%s,%s) skipped: %s",
                        ox, oy, self._offsets_skipped)
            return spec, None
        self._offsets_skipped = None
        disp = self._display_size or {}
        mode = cfg.get("scaling_mode", "fit")
        pct = cfg.get("scale_percent", 100)
        geom = dmod.render_geometry(
            mode, vw, vh, disp.get("w"), disp.get("h"), pct, ox, oy)
        if geom["filter"]:
            # crop+pad canvas in *video* px — the fullscreen
            # surface never moves; content is positioned inside
            # it. See display.canvas_geometry for the math.
            options.append(f"video-filter={geom['filter']}")
            self._last_filter = geom["filter"]
            log.info("offsets via %s (src=%s rect=%s)",
                     geom["filter"], src, geom["content_rect"])
        else:
            log.info("offsets (%s,%s) resolve to identity — "
                     "content already fills the canvas", ox, oy)
        return spec, None

    def _source_dims(self, path, meta):
        return _source_dims(path, meta)

    def _bake_then_play(self, handle, plan, loop, media_type,
                        start_ms):
        """Bake the canvas file with ffmpeg, then queue playback on the
        executor. Async so play() doesn't block the API/scene thread on
        a transcode. If this play was superseded (stop/new play), the
        handle is already done and we abandon the bake result."""
        try:
            self._canvas_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("canvas dir unavailable: %s", e)
        dst = plan["dst"]
        ok = dst.exists()
        err = None
        if not ok:
            args = dmod.bake_ffmpeg_args(
                plan["src"], dst, plan["spec"], is_image=plan["is_image"])
            log.info("canvas bake start: %s", " ".join(args))
            try:
                self._bake_proc = _procs.REGISTRY.track(
                    subprocess.Popen(
                        args, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, text=True),
                    "ffmpeg-bake")
                _, serr = self._bake_proc.communicate(timeout=300)
                ok = self._bake_proc.returncode == 0
                err = (serr or "").strip()[-400:] or None
            except Exception as e:
                ok, err = False, str(e)
            finally:
                _procs.REGISTRY.untrack(self._bake_proc)
                self._bake_proc = None
        if self._handle is not handle or handle.done.is_set():
            return  # superseded while baking — drop the result
        if not ok:
            self._offsets_skipped = (
                f"canvas bake failed: {err or 'unknown'} — "
                "playing original unpositioned")
            log.warning(self._offsets_skipped)
            spec, _ = self._media_spec(
                plan["src"], loop, None, start_ms,
                media_type=media_type, _skip_positioning=True)
            spec["dur_hint"] = plan.get("dur_hint")
            self._exec.submit("play", lambda: self._exec_play(spec))
            return
        self._baked = (plan["spec"]["canvas"][0],
                       plan["spec"]["canvas"][1])
        log.info("canvas baked -> %s rect=%s", dst, plan["content_rect"])
        options = []
        if loop:
            options.append("input-repeat=-1")
        if media_type == "image":
            options.append("image-duration=-1")
        if start_ms:
            options.append(f"start-time={max(0, start_ms) / 1000.0}")
        spec = {"path": str(dst), "options": options,
                "dur_hint": plan.get("dur_hint"),
                "start_ms": start_ms or 0, "loop": bool(loop)}
        self._exec.submit("play_baked",
                          lambda: self._exec_play(spec))

    def _exec_play(self, spec):
        """EXECUTOR-SIDE: all native calls live here — media_new/options,
        list build/advance, fullscreen. Never call from a request thread."""
        t0 = time.monotonic()
        had_content = self._armed_media   # a pause can only linger if
        self._armed_media = True          # this player already ran real
        self._warming = False             # media (superseded hold)
        self._ensure_mlp()
        media = self._inst.media_new(spec["path"])
        for opt in spec["options"]:
            media.add_option(opt)
        # The commissioned transition mechanism: while a live item is the
        # last in its list, the incoming clip is APPENDED and the player
        # advances — an item change inside the one vout, never a window
        # teardown. A cut during a multi-item queue abandons the queue
        # (fresh list); a stopped/ended list restarts the same way.
        start = spec.get("start_ms") or 0
        # The live-item decision is PROVEN by the player's current media,
        # not by counted NextItemSet events — real libvlc also emits
        # NextItemSet for a list's first item, so event counting drifts
        # off-by-one on hardware while the fake models index-0. This is
        # the one place the seam path is chosen; it must be exact.
        idx = self._media_index()
        if idx >= 0:
            self._item_pos = idx
        live = (self._list is not None
                and self._item_pos == len(self._mrls) - 1)
        log.info("exec_play live=%s item_pos=%d mrls=%d",
                 live, self._item_pos, len(self._mrls))
        # R0073–R0077: any repeat mode still armed on the MLP must be
        # cleared BEFORE the advance/replace decision — with 'repeat'
        # set the player honours the pending iteration first and
        # replays the outgoing clip once (~full duration) before the
        # appended item maps. Clearing is always safe (only pre-armed
        # 'repeat' broke older builds); the requested mode is re-armed
        # after the play commits.
        self._set_playback_mode(False)
        advanced = False
        if live:
            if self._list.add_media(media) == 0:
                self._mrls.append(media.get_mrl())
                # Append BEFORE next() — the NextItemSet event this
                # advance emits resolves the new item's start offset
                # from this list.
                self._list_starts.append(start)
                self._item_start_ms = start
                try:
                    if self._holding:
                        log.info("end-hold released — advancing over "
                                 "held final frame")
                    self._mp.set_pause(0)   # release an end/comp hold —
                except Exception:           # next() on a paused player
                    pass                    # may not advance
                self._holding = False   # the seam owns the flag now
                advanced = self._mlp.next() >= 0
                if advanced:
                    # Claim the appended index as the tracked item
                    # BEFORE consulting native state — a stale
                    # 'playing'/'vout' from the outgoing item can then
                    # never satisfy this generation's identity gate
                    # while libvlc is still mid-advance (R0073).
                    expected = len(self._mrls) - 1
                    self._item_pos = expected
                    idx = self._media_index()
                    if idx != expected:
                        # 'next()>=0' that did NOT change the native
                        # item is an advisory success, not an advance
                        # (repeat swallowed it) — force the appended
                        # item or fall back to a fresh list.
                        play_at = getattr(
                            self._mlp, "play_item_at_index", None)
                        ok = -1
                        try:
                            ok = play_at(expected) if play_at else -1
                        except Exception:
                            ok = -1
                        if ok >= 0:
                            log.info("advance forced via "
                                     "play_item_at_index(%d)", expected)
                        else:
                            log.warning("next() did not advance "
                                        "native item (idx=%s want=%d) "
                                        "— fresh list", idx, expected)
                            advanced = False
        if not advanced:
            self._list_starts = [start]
            self._item_start_ms = start
            self._holding = False
            if had_content:
                # the reused player may still carry a superseded
                # end-hold pause — a fresh list must not inherit a
                # frozen player
                try:
                    self._mp.set_pause(0)
                except Exception:
                    pass
            self._fresh_list(media)
        # Seed the item's duration from the container itself — bound to
        # THIS spec (no cross-play races) and NEVER a cold probe: a
        # wedged which()/ffprobe on the executor is a fatal-class stall.
        # 'length' events then only CONFIRM it; the end-hold can arm on
        # real positions even if libvlc's LengthChanged never lands.
        # Keyed to the item index so the next_item reset re-applies it
        # for THIS item only.
        hint = spec.get("dur_hint")
        if hint is None:
            hint = _am.cached_media_duration_ms(spec["path"])
        self._dur_hint = (len(self._mrls) - 1, hint)
        self._dur_hint_ms = hint
        if hint:
            self._tracker.duration_ms = hint
        if self._display_cfg.get("fullscreen", True):
            try:
                self._mp.set_fullscreen(True)
            except Exception:
                pass
        self._tracker.item_index = self._item_pos
        self._set_playback_mode(bool(spec.get("loop")))
        # The player now observably belongs to THIS generation — terminal
        # notifications tagged with this serial are admissible from here.
        self._exec_serial = getattr(self, "_play_serial", 0)
        # timestamped arm cost — the cold-vs-warm commissioning metric:
        # this is the span that sits inside a scene transition.
        log.info("exec_play armed in %dms (%s)",
                 int((time.monotonic() - t0) * 1000), spec["path"])

    def _fresh_list(self, media):
        """EXECUTOR-SIDE: replace the live list with a one-item list —
        the cold-start and queue-abandon path. The old item's terminal
        events are superseded the moment they arrive — the serial tag
        and observable-state verify retire them; no ledger needed."""
        ml = self._inst.media_list_new()
        ml.add_media(media)
        self._list = ml
        self._mrls = [media.get_mrl()]
        self._item_pos = 0
        self._next_queued = False
        self._mlp.set_media_list(ml)
        self._mlp.play()

    def _exec_play_list(self, specs):
        """EXECUTOR-SIDE: queued sequential advance — one list, all items;
        the MLP advances at each item end inside the same vout (the
        PoC-C commissioned pair mechanism)."""
        had_content = self._armed_media
        self._armed_media = True
        self._warming = False
        self._ensure_mlp()
        ml = self._inst.media_list_new()
        self._mrls = []
        for spec in specs:
            media = self._inst.media_new(spec["path"])
            for opt in spec["options"]:
                media.add_option(opt)
            ml.add_media(media)
            self._mrls.append(media.get_mrl())
        self._list = ml
        self._item_pos = 0
        self._next_queued = len(specs) > 1
        self._list_starts = [s.get("start_ms") or 0 for s in specs]
        self._item_start_ms = self._list_starts[0] \
            if self._list_starts else 0
        self._holding = False
        # clear any repeat mode the previous play armed — it must not
        # apply to the new list's first item
        self._set_playback_mode(False)
        if had_content:
            # a superseded end-hold pause must not freeze the new list
            try:
                self._mp.set_pause(0)
            except Exception:
                pass
        self._mlp.set_media_list(ml)
        self._mlp.play()
        hint = specs[0].get("dur_hint") if specs else None
        if hint is None:
            hint = _am.cached_media_duration_ms(specs[0]["path"])
        self._dur_hint = (0, hint)
        self._dur_hint_ms = hint
        if hint:
            self._tracker.duration_ms = hint
        if self._display_cfg.get("fullscreen", True):
            try:
                self._mp.set_fullscreen(True)
            except Exception:
                pass
        self._tracker.item_index = self._item_pos
        self._set_playback_mode(False)
        self._exec_serial = getattr(self, "_play_serial", 0)
        log.info("exec_play_list armed %d item(s)", len(specs))

    def _kill_bake_proc(self):
        p = self._bake_proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def play(self, path, loop=False, media_type=None, meta=None, start_ms=None):
        if self._exec_fatal:
            # Executor deadlocked in a native call — a queued play would
            # sit forever and report STARTING falsely. Reject honestly.
            t = self._tracker
            t.status = C.PB_STALLED
            t.last_error = "media executor deadlocked — restart required"
            handle = PlaybackHandle()
            handle.finish(t.last_error)
            return handle
        self.ensure_underlay()
        self._kill_bake_proc()
        self._cancel_comp_hold()
        self._cancel_end_hold_timer()
        self._warming = False          # real media owns the events now
        # _holding is NOT cleared here — it is the incoming play's
        # responsibility (cleared in _exec_play once the advance or
        # fresh list is committed) so the held-frame release log is
        # honest and _maybe_hold stays inert through the arm window.
        self._last_filter = None
        self._offsets_skipped = None
        self._baked = None
        self._finish()                 # close the previous handle
        self._last_play = (str(path), loop, media_type, meta or {})
        self._play_serial = getattr(self, "_play_serial", 0) + 1
        self._seen_item_events = set()
        self._item_played_at = 0.0
        # playback identity/cadence (long-uptime AV-sync diagnostics):
        # count of plays since process start + idle gap before this one
        self._plays = getattr(self, "_plays", 0) + 1
        now_mono = time.monotonic()
        self._idle_since_play_ms = (
            None if not getattr(self, "_last_play_mono", None)
            else round((now_mono - self._last_play_mono) * 1e3, 1))
        self._last_play_mono = now_mono
        t = self._tracker
        t.requested_mono = now_mono    # play() call — request anchor
        # clear prior-play stamps — played_at/vout_at are once-set
        # gates; carrying them across plays made
        # request_to_playing_ms a negative span (R0116/R0117)
        t.played_at = None
        t.vout_at = None
        t.generation = self._play_serial
        t.player_session = self._player_session
        t.item_index = None
        t.loop = bool(loop)
        t.loop_iterations = 0
        t.playback_mode = None    # re-stamped by _set_playback_mode
        t.dialogue = bool((meta or {}).get("dialogue") or
                          (meta or {}).get("is_dialogue"))
        t.status = C.PB_STARTING
        t.vout_mapped = False          # honesty: active ≠ on-screen —
                                       # 'vout' flips this when the
                                       # first frame actually maps
        t.audio_tracks = None          # probed via ffprobe — until then
                                       # the clip's audio is unknown
        t.position_ms = None
        t.duration_ms = None
        handle = PlaybackHandle()
        spec, bake = self._media_spec(
            path, loop, meta, start_ms, media_type=media_type)
        # The item's own container duration — memo-hit after the AvLink
        # attach probed this exact path (free, non-blocking). Seeded into
        # the tracker at exec time so the end-hold arms on real positions
        # even when libvlc's LengthChanged never lands — and so a stale
        # carryover length can be REJECTED against file truth.
        spec["dur_hint"] = _am.cached_media_duration_ms(str(path))
        self._handle = handle
        self._geometry_pending = True
        if bake:
            # Async transcode onto the canvas; playback starts when done.
            # Status stays 'starting' — Studio sees the delay honestly.
            bake["dur_hint"] = spec["dur_hint"]
            threading.Thread(
                target=self._bake_then_play,
                args=(handle, bake, loop, media_type, start_ms),
                daemon=True).start()
        else:
            self._exec.submit("play", lambda: self._exec_play(spec))
        handle._cancel = self.stop
        log.info("play queued %s loop=%s", path, loop)
        return handle

    def play_list(self, specs):
        """Queued sequential transition — the PoC-C commissioned
        mechanism: items advance inside ONE vout (no window teardown at
        the seam) and each following item's predecoded audio is early-armed
        inside the outgoing item's lead window by the AvLink TransSeq.
        Dynamic orchestration is untouched — this is an explicit opt-in
        surface, never a flattened-experience requirement. Returns the
        PlaybackHandle for the LAST item's lifecycle."""
        if self._exec_fatal:
            t = self._tracker
            t.status = C.PB_STALLED
            t.last_error = "media executor deadlocked — restart required"
            handle = PlaybackHandle()
            handle.finish(t.last_error)
            return handle
        self.ensure_underlay()
        self._kill_bake_proc()
        self._cancel_comp_hold()
        self._cancel_end_hold_timer()
        self._warming = False
        self._last_filter = None
        self._offsets_skipped = None
        self._baked = None
        self._finish()
        self._last_play = (str(specs[0]["path"]), False,
                           specs[0].get("media_type"), {})
        self._play_serial = getattr(self, "_play_serial", 0) + 1
        self._seen_item_events = set()
        self._item_played_at = 0.0
        t = self._tracker
        t.generation = self._play_serial
        t.player_session = self._player_session
        t.item_index = None
        t.loop = False
        t.loop_iterations = 0
        t.playback_mode = None
        t.dialogue = False
        t.status = C.PB_STARTING
        t.vout_mapped = False
        t.audio_tracks = None
        t.position_ms = None
        t.duration_ms = None
        handle = PlaybackHandle()
        self._handle = handle
        self._geometry_pending = True
        self._exec.submit("play_list", lambda: self._exec_play_list(specs))
        handle._cancel = self.stop
        log.info("play_list queued %d item(s)", len(specs))
        return handle

    def begin_play(self):
        """MediaEngine-side lifecycle ownership: bump the item epoch the
        instant a play is ISSUED — before the AvLink attach and long
        before the executor op. Queued holds and in-flight synthesized
        terminal events carrying the old epoch die on arrival; the
        window between attach and _exec_play is covered too."""
        self._play_serial = getattr(self, "_play_serial", 0) + 1
        self._seen_item_events = set()
        self._item_played_at = 0.0
        self._item_start_ms = 0
        return self._play_serial

    def item_index(self):
        """Current item position within the live list — driven by
        MediaListPlayerNextItemSet events, never a native call."""
        return self._item_pos if self._list is not None else -1

    def set_paused(self, paused):
        """Executor-side pause/resume — TransSeq video holds."""
        def _do():
            try:
                if self._mp is not None:
                    self._mp.set_pause(1 if paused else 0)
            except Exception:
                pass
        self._exec.submit("seq_pause", _do, _VlcExecutor.PRIO_CONTROL)

    def _stop_current(self):
        """Never stop a PAUSED input directly — libvlc 3.0 can wedge
        inside media_player_stop waiting for the input thread to leave
        the pause cond-wait (the v0.6.9 physical executor stall).
        Unpause first, then stop the list. The serial bump retires this
        generation's in-flight event candidates; the stop's own
        'stopped' verifies (mlp is genuinely Stopped) and absorbs into
        the already-written terminal status."""
        self._play_serial = getattr(self, "_play_serial", 0) + 1
        self._cancel_end_hold_timer()
        try:
            if self._mp is not None:
                self._mp.set_pause(0)
        except Exception:
            pass
        try:
            if self._mlp is not None:
                self._mlp.stop()
        except Exception:
            pass
        # never leave a stale repeat mode on the player — the next
        # fresh play must not inherit a pending repeat iteration
        self._set_playback_mode(False)
        self._list = None
        self._mrls = []
        self._item_pos = 0
        self._item_played_at = 0.0
        self._item_start_ms = 0
        self._list_starts = []
        self._next_queued = False
        self._dur_hint = None
        self._dur_hint_ms = None
        # The stop is THIS generation's control op — its 'stopped'
        # notification is admissible (observable state is ours now).
        self._exec_serial = getattr(self, "_play_serial", 0)

    def stop(self):
        self._kill_bake_proc()
        self._cancel_comp_hold()
        self._cancel_end_hold_timer()
        self._holding = False
        self._warming = False
        self._exec.submit("stop", self._stop_current,
                          _VlcExecutor.PRIO_CONTROL)
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()

    def release(self):
        """Release the video surface — destroys the list player so its
        window closes and the desktop becomes accessible (maintenance).
        The underlay must go too or maintenance would still show black."""
        self._kill_bake_proc()
        self._cancel_comp_hold()
        self._cancel_end_hold_timer()
        self._holding = False
        self._warming = False
        self._underlay_wanted = False

        def _do():
            self._drop_underlay_now()
            self._stop_current()
            try:
                if self._mp is not None:
                    self._mp.set_fullscreen(False)
            except Exception:
                pass
            for obj in (self._mp, self._mlp):
                try:
                    if obj is not None:
                        obj.release()
                except Exception:
                    pass
            self._mp = None
            self._mlp = None
        self._exec.submit("release", _do, _VlcExecutor.PRIO_CONTROL)
        self._player = None
        log.info("libvlc player release queued — surface dropping")

    def set_volume(self, level):
        # --no-audio players have no aout to set volume on — clip
        # loudness is the predecoded source's gain in the mixer,
        # driven by AudioEngine._push_volume on the media instance.
        # The stored level stays for the `media.volume` reporting API.
        super().set_volume(level)

    def executor_state(self):
        return self._exec.state()

    def tracker_position(self):
        """CACHED position/duration from the event-driven tracker — never
        a libvlc call. Request/status threads must not touch libvlc: a
        native get_time blocks on the player lock while a held/transitioning
        input holds the input lock, which wedged 49 HTTP threads on the
        physical Pi (v0.6.9)."""
        t = self._tracker
        return t.position_ms, t.duration_ms


# ---------------------------------------------------------------------------
# cvlc subprocess backend — fit/stretch only, limited lifecycle
# ---------------------------------------------------------------------------

class CvlcBackend(PlayerBackend):
    name = "cvlc"

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        self._tracker = tracker
        self._display_cfg = display_cfg
        self._display_size = display_size
        self._on_event = on_event
        self._proc = None
        self._handle = None
        self._u_proc = None
        self._underlay_path = None
        self._underlay_enabled = bool(
            display_cfg.get("persistent_underlay", True))
        self._canvas_dir = Path(
            getattr(config, "media_dir", ".")) / ".canvas"

    # Persistent black underlay — a dedicated cvlc process looping the black
    # frame fullscreen. Its window outlives every per-clip process, so the
    # desktop is never exposed between clips (same role as the libvlc
    # underlay; see LibVlcBackend.ensure_underlay).
    def set_underlay_source(self, path):
        self._underlay_path = str(path) if path else None

    def ensure_underlay(self):
        if (not self._underlay_enabled or self._u_proc is not None
                or not self._underlay_path
                or not self._display_cfg.get("fullscreen", True)):
            return
        cmd = ["cvlc", "--no-video-title-show", "--quiet", "--no-audio",
               "--mouse-hide-timeout=500"]
        if self._display_cfg.get("fullscreen", True):
            cmd.append("--fullscreen")
        cmd += ["--loop", str(self._underlay_path)]
        try:
            self._u_proc = _procs.REGISTRY.track(
                subprocess.Popen(
                    cmd, env=self._env(),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
                "cvlc-underlay")
            log.info("black underlay surface active (cvlc)")
        except OSError as e:
            log.warning("black underlay unavailable: %s", e)
            self._u_proc = None

    def drop_underlay(self):
        p, self._u_proc = self._u_proc, None
        try:
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
        finally:
            _procs.REGISTRY.untrack(p)

    def release(self):
        self.drop_underlay()
        self.stop()

    def _env(self):
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (self.config.display_env or {}).items()})
        env.setdefault("DISPLAY", ":0")
        return env

    def play(self, path, loop=False, media_type=None, meta=None):
        self.ensure_underlay()
        self.stop()
        self._tracker.status = C.PB_STARTING
        handle = PlaybackHandle()
        # positioning_mode=bake: pre-render the canvas via ffmpeg — gives
        # this backend offset support and removes any dependence on VLC's
        # filter chain (the v0.6.3 physical failure mode).
        if not self._tracker.internal:
            plan = canvas_bake_plan(self._display_cfg, self._display_size,
                                    self._canvas_dir, path, meta, media_type)
            if plan and "skipped" not in plan:
                ok, err = run_bake_sync(plan)
                if ok:
                    path = plan["dst"]
                else:
                    log.warning("canvas bake failed (%s) — "
                                "playing original", err)
            elif plan:
                log.warning("offsets skipped: %s", plan["skipped"])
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
            self._proc = _procs.REGISTRY.track(
                subprocess.Popen(
                    cmd, env=self._env(),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
                "cvlc-play")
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
            _procs.REGISTRY.untrack(proc)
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
        p = self._proc
        try:
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                self._tracker.status = C.PB_STOPPED
        finally:
            _procs.REGISTRY.untrack(p)
        self._proc = None
        if self._handle and not self._handle.done.is_set():
            self._handle.finish()


# ---------------------------------------------------------------------------
# Null backend — full synthetic lifecycle for dev/tests
# ---------------------------------------------------------------------------

class NullBackend(PlayerBackend):
    name = "null"
    reports_position = True
    supports_offsets = True
    supports_hold_frame = True  # simulated — nothing real to retain

    def __init__(self, config, tracker, display_cfg, display_size, on_event):
        super().__init__(config)
        self._tracker = tracker
        self._display_cfg = display_cfg
        self._display_size = display_size
        self._on_event = on_event
        self.current = None
        self._handle = None
        self._started = None
        self._duration_ms = 1000
        self._last_meta = {}

    def reapply_geometry(self):
        """Computes what the calibration would do — lets tests verify that
        config changes reach the backend without a real vout."""
        meta = self._last_meta
        try:
            vw = int(meta.get("width") or 0)
            vh = int(meta.get("height") or 0)
        except (TypeError, ValueError):
            vw = vh = 0
        disp = self._display_size or {}
        cfg = self._display_cfg
        self.last_geometry = dmod.render_geometry(
            cfg.get("scaling_mode", "fit"), vw, vh,
            disp.get("w"), disp.get("h"),
            cfg.get("scale_percent", 100),
            cfg.get("offset_x", 0), cfg.get("offset_y", 0))

    def play(self, path, loop=False, media_type=None, meta=None):
        self._last_meta = meta or {}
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
        # Always a dict (empty when undetected) so the backend's shared
        # reference can be mutated in place when geometry is learned later.
        self.display_size = self._detect_display_size(config) or {}
        # Detected/configured dims are needed BEFORE validation — offset
        # limits are ±display-dimension dynamic, not the old fixed ±500.
        self.display_cfg, problems = dmod.validate_display_config(
            getattr(config, "display", {}) or {}, self.display_size)
        if problems:
            log.warning("display config problems: %s", problems)
        self.tracker = PlaybackTracker(backend_name="pending")
        self._on_event_cb = on_event
        self.backend = self._select_backend(config)
        self.tracker.backend = self.backend.name
        self.black_frame = Path(config.media_dir) / ".black.png"
        self.test_frame = Path(config.media_dir) / ".testpattern.png"
        self._current = None
        self._play_lock = threading.Lock()
        self._surface_released = False
        self._generation = 0
        self._end_black = False      # auto-return to black on clip end/error
        self._test_timer = None
        self._black_timer = None     # deferred black during a frame hold
        self._black_shown = False    # dormant black already on surface
        self._ensure_black_frame()
        # Embedded-audio link (PoC B2) — late-bound: the audio engine
        # is created after the media engine; attach_audio() wires it.
        self._av = None
        self._list_paths = []         # queued items of a play_list run
        self._prebake = {"running": False, "total": 0, "done": 0,
                         "failed": 0, "skipped": 0}
        self._prebake_pending = []
        self._prebake_lock = threading.Lock()
        # Persistent black underlay below every content vout — the first
        # window mapped, before any playback can expose the desktop.
        self.backend.set_underlay_source(self.black_frame)
        self.backend.ensure_underlay()
        # Speculative warm-up — OFF by default (rc.9 defect #003): the
        # warm cycle plays+stops a black frame on each slot at boot and
        # repeatedly wedged the executor in native teardown before any
        # user playback. Reliability takes precedence over first-frame
        # latency — seamless transitions do not depend on it (the swap
        # architecture is unchanged; the first run just pays cold codec
        # cost). Explicit opt-in via media.player_warmup=true is logged
        # LOUDLY — never silently re-enabled; a prior warm_* stall in
        # the recovery journal disables it regardless of config.
        mcfg = dict(getattr(config, "media", {}) or {})
        warmup_cfg = bool(mcfg.get("player_warmup", False))
        warmup_rec = bool(mcfg.get("warm_disabled_recovery"))
        self._warmup = {"configured": warmup_cfg,
                        "recovery_disabled": warmup_rec}
        if warmup_cfg and warmup_rec:
            log.warning("player warm-up requested but a prior warm-up "
                        "stall disables it — staying off")
        elif warmup_cfg:
            log.warning("speculative player warm-up ENABLED "
                        "(media.player_warmup=true) — a documented "
                        "executor-deadlock trigger")
            self.backend.warm_players(self.black_frame)
        else:
            log.info("player warm-up disabled "
                     "(media.player_warmup=false)")
        log.info("media engine: backend=%s display=%s cfg=%s",
                 self.backend.name, self.display_size, self.display_cfg)

    def attach_audio(self, audio_engine):
        """Late binding — the AudioEngine is created after the
        MediaEngine; ONE call wires PoC-B2 predecoded embedded audio
        for every subsequent play (armed at video Playing, released
        with the clip)."""
        from .av_link import AvLink
        acfg = dict(getattr(self.config, "audio", {}) or {})
        mcfg = getattr(self.config, "media", {}) or {}
        acfg.setdefault("transition_lead_ms",
                        mcfg.get("transition_lead_ms"))
        self._av = AvLink(audio_engine, self.backend, acfg)
        log.info("av link attached — embedded clip audio predecoded "
                 "into the unified mixer (av_sync=%dms)",
                 self._av.av_sync_ms)

    def _av_release(self, reason):
        if self._av is not None:
            self._av.release(reason=reason)

    def _av_on_next_item(self):
        """The MLP advanced inside the vout — promote the queued attach
        and predecode the item after next (one lookahead), mirroring
        PoC C's early-arm chain across multi-item lists."""
        idx = (self.backend.item_index()
               if hasattr(self.backend, "item_index") else -1)
        if idx <= 0:
            # Initial NextItemSet (real libvlc emits one for a list's
            # FIRST item too) or an unresolved index — not an advance.
            return
        self._av.promote_next()
        paths = self._list_paths
        nxt = idx + 1
        if paths and 0 <= nxt < len(paths):
            self._av.attach_next(paths[nxt], boundary=idx,
                                 media_type=infer_media_type(paths[nxt]),
                                 exec_id=self.tracker.exec_id)

    def _ensure_black_frame(self):
        """Validate the cached black PNG with a real decode; regenerate if
        missing or corrupt (a stale bad asset from an older version must not
        survive the upgrade)."""
        if self.black_frame.exists():
            ok, info = dmod.validate_png(
                self.black_frame.read_bytes())
            if ok:
                return True
            log.warning("cached black frame invalid (%s) — regenerating",
                        info)
        try:
            data = dmod.black_png_bytes(64, 64)
            self.black_frame.write_bytes(data)
            ok, info = dmod.validate_png(data)
            if not ok:
                log.error("generated black frame failed validation: %s", info)
                return False
            return True
        except OSError as e:
            log.error("cannot write black frame: %s", e)
            return False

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
        probed = diagnostics.probe_display(
            getattr(config, "display_env", None))
        if probed.get("width") and probed.get("height"):
            return {"w": probed["width"], "h": probed["height"],
                    "source": "detected"}
        return None

    def refresh_display(self):
        """Re-probe the compositor/display and adopt effective geometry —
        no restart required (MM-005). Returns the fresh detection dict."""
        from . import diagnostics
        probed = diagnostics.probe_display(
            getattr(self.config, "display_env", None))
        if probed.get("width") and probed.get("height"):
            if self.display_size is None:
                self.display_size = {}
            self.display_size.update(
                w=probed["width"], h=probed["height"], source="detected")
            log.info("display refreshed: %sx%s via %s",
                     probed["width"], probed["height"], probed.get("source"))
            if self.tracker.status == C.PB_ACTIVE or self.tracker.internal:
                self.backend.reapply_geometry()
        else:
            log.warning("display refresh: no geometry detected (%s)",
                        probed.get("source"))
        return probed

    def _on_event(self, name, snapshot):
        if self.tracker.internal:
            return  # internal frames never emit lifecycle events
        # PoC B2 co-start: 'playing' arms the predecoded source (+ the
        # calibrated video hold); terminal events release it.
        if self._av is not None:
            if name == "playing":
                self._av.on_playing()
            elif name == "next_item":
                self._av_on_next_item()
            elif name == "paused":
                # Operator pause only — an end-hold or av-sync comp-hold
                # pause MUST let the dialogue keep flowing (that hold IS
                # the sync compensation). Backend flags distinguish.
                if not getattr(self.backend, "_holding", False) and \
                        not getattr(self.backend, "_comp_holding", False):
                    self._av.on_pause()
            elif name in ("stopped", "ended", "error"):
                self._av_release(name)
        # Manual playback reaching its end returns the surface to the safe
        # black state — a finished or failed clip must never leave the last
        # frame frozen or the desktop exposed. (Animation-driven clips set
        # _end_black=False; the animation engine owns those transitions.)
        if name in ("ended", "error") and self._end_black:
            if name == "ended" and getattr(self.backend, "_holding", False):
                # v0.6.8: the backend is holding the clip's final frame
                # fullscreen — defer the black surface briefly so a
                # follow-up play() (scene transition) can swap over the
                # held frame with zero black exposure. If none arrives,
                # _deferred_black restores the safe state anyway.
                self._defer_black()
            else:
                log.info("playback %s — returning to black surface", name)
                # Off the libvlc event thread (reentrancy), but without the
                # old 0.2s delay that widened the window-less gap.
                threading.Thread(target=self.black, daemon=True).start()
        elif name == "ended" and not self._end_black:
            # Lifecycle-owned clip (experience scene, sequence shot,
            # animation clip): its owner decides the visual transition.
            # A held final frame stays on screen until the next play
            # advances over it — no black is implied by completion.
            log.info("clip ended — %s (lifecycle-owned)",
                     "final frame held" if getattr(
                         self.backend, "_holding", False)
                     else "no auto-black")
        if self._on_event_cb:
            self._on_event_cb(name, snapshot)

    def _defer_black(self):
        gen = self._generation
        self._black_timer = threading.Timer(
            C.MEDIA_END_HOLD_S, self._deferred_black, args=(gen,))
        self._black_timer.daemon = True
        self._black_timer.start()
        log.info("final frame held — black deferred %.1fs",
                 C.MEDIA_END_HOLD_S)

    def _deferred_black(self, generation):
        if generation != self._generation:
            return   # a new play arrived — the swap took over seamlessly
        log.info("no follow-up playback — restoring black surface")
        self.black(_gen=generation)

    # -- display configuration ---------------------------------------------------

    def set_display_config(self, cfg):
        """Validate + apply a display config. Returns (problems, applied).

        IMPORTANT: display_cfg / display_size are mutated IN PLACE — the
        backend holds references to these exact dicts. Rebinding them was
        the v0.2.0 defect that made every calibration control a no-op.
        """
        # Resolution changes must land before validation — offset limits
        # are ±display-dimension and must clamp against the NEW dims.
        applied = {"applied_now": [], "pending": [], "unsupported": []}
        problems = []
        disp = (cfg or {}).get("resolution")
        if disp:
            try:
                w, h = str(disp).lower().split("x")
                if self.display_size is None:
                    self.display_size = {}
                self.display_size.update(
                    w=int(w), h=int(h), source="configured")
                applied["applied_now"].append("resolution")
            except (ValueError, AttributeError):
                problems.append("resolution must be like 600x1024")
        merged = {**self.display_cfg, **(cfg or {})}
        new_cfg, val_problems = dmod.validate_display_config(
            merged, self.display_size)
        problems.extend(val_problems)
        self.display_cfg.clear()
        self.display_cfg.update(new_cfg)

        # Non-black background is outside libvlc's letterbox colour control —
        # stored for Studio preview/test pattern but reported honestly.
        if cfg.get("background_color", "#000000") not in ("#000", "#000000"):
            applied["unsupported"].append(
                "background_color (rendering is always black)")

        if "hide_cursor" in cfg:
            applied["pending"].append("hide_cursor (applies on restart)")

        # Underlay applies live — it's a separate surface, not tied to the
        # content vout's lifecycle.
        if "persistent_underlay" in cfg:
            self.backend._underlay_enabled = bool(
                self.display_cfg.get("persistent_underlay", True))
            if self.backend._underlay_enabled:
                self.backend.ensure_underlay()
            else:
                self.backend.drop_underlay()
            applied["applied_now"].append("persistent_underlay")

        # Seamless mode flips on the next play() — no restart needed.
        if "seamless_transitions" in cfg:
            applied["applied_now"].append(
                "seamless_transitions (next playback)")

        # Geometry + fullscreen apply live on libvlc; cvlc reads config only
        # at process spawn → next play.
        playing = self.tracker.status == C.PB_ACTIVE or self.tracker.internal
        if self.backend.name == "libvlc":
            if playing:
                self.backend.reapply_geometry()
                applied["applied_now"].extend(
                    ["scaling_mode", "scale_percent", "fullscreen"])
            else:
                applied["pending"].append("geometry (no active playback)")
            if "offset_x" in cfg or "offset_y" in cfg:
                if self.tracker.status == C.PB_ACTIVE:
                    pos, _ = self.backend.tracker_position()
                    if self.backend.reapply_offsets(pos):
                        applied["applied_now"].append(
                            "offsets (playback restarted at position)")
                    else:
                        applied["pending"].append("offsets (next playback)")
                else:
                    applied["pending"].append("offsets (next playback)")
        elif playing:
            applied["pending"].append(
                f"all display settings (backend '{self.backend.name}' "
                "applies them on next playback)")
        log.info("display config set: cfg=%s applied=%s problems=%s",
                 new_cfg, applied, problems)
        return problems, applied

    # -- canvas pre-bake ---------------------------------------------------------

    def prebake_canvases(self, assets):
        """Warm the .canvas cache for deployed assets under the CURRENT
        geometry — the per-asset first-play ffmpeg transcode moves to
        deploy time so seamless runs don't glitch on a cold bake. Pure
        ffmpeg work (run_bake_sync) — no libvlc calls, safe alongside
        playback. Runs on a daemon thread; progress in display_status.

        assets: [{"path": ..., "meta": {...}, "asset_id": ...}].
        """
        if self.display_cfg.get("positioning_mode", "bake") != "bake":
            return {"started": False,
                    "reason": "positioning_mode is not 'bake'"}
        canvas_dir = Path(self.config.media_dir) / ".canvas"
        jobs, skipped = [], 0
        for a in assets or []:
            path = a.get("path")
            if not path:
                continue
            media_type = infer_media_type(path, a.get("meta"))
            if media_type == "audio":
                skipped += 1
                continue
            plan = canvas_bake_plan(self.display_cfg, self.display_size,
                                    canvas_dir, path, a.get("meta"),
                                    media_type)
            if not plan or "skipped" in plan or plan["dst"].exists():
                skipped += 1
                continue
            jobs.append({"asset_id": a.get("asset_id"),
                         "path": str(path), "plan": plan})
        state = self._prebake
        with self._prebake_lock:
            if state.get("running"):
                # merge into the in-flight run — deploy-time asset
                # uploads arrive as one call per asset and must all
                # reach the queue.
                state["total"] += len(jobs)
                state["skipped"] += skipped
                self._prebake_pending.extend(jobs)
                return {"started": True, "queued": len(jobs)}
            state.update({"running": True, "total": len(jobs),
                          "done": 0, "failed": 0, "skipped": skipped})
            self._prebake_pending.extend(jobs)
            if not jobs:
                state["running"] = False
                return {"started": True, "total": 0, "skipped": skipped}

        def work():
            while True:
                with self._prebake_lock:
                    if not self._prebake_pending:
                        state["running"] = False
                        log.info("canvas prebake complete: %d baked, "
                                 "%d skipped, %d failed", state["done"],
                                 state["skipped"], state["failed"])
                        return
                    j = self._prebake_pending.pop(0)
                ok, err = run_bake_sync(j["plan"])
                if ok:
                    state["done"] += 1
                else:
                    state["failed"] += 1
                    log.warning("prebake failed for %s: %s", j["path"], err)
        threading.Thread(target=work, daemon=True,
                         name="canvas-prebake").start()
        return {"started": True, "total": state["total"],
                "skipped": skipped}

    def prebake_status(self):
        return dict(self._prebake)

    # -- playback ----------------------------------------------------------------

    def play(self, path, loop=False, media_type=None, asset_id=None,
             asset_name=None, meta=None, end_black=True, category=None,
             exec_id=None):
        """Serialized playback entry — a playlock + generation counter keeps
        rapid successive commands from interleaving tracker updates."""
        with self._play_lock:
            self._cancel_test()
            self._generation += 1
            bp = getattr(self.backend, "begin_play", None)
            if bp:
                bp()        # epoch advances BEFORE the attach — stale
            self._surface_released = False
            self._black_shown = False
            self._end_black = bool(end_black) and not loop
            self._list_paths = []
            t = self.tracker
            t.asset_id = asset_id
            t.asset_name = asset_name or os.path.basename(str(path))
            t.category = category or (meta or {}).get("category")
            t.status = C.PB_RECEIVED
            t.last_error = None
            t.loop = bool(loop)
            t.on_complete = ("loop" if loop else
                             "black" if self._end_black else "hold")
            # declared dialogue -> embedded audio suppresses guest
            # detection; absent/False -> non-dialogue media must not
            # hold the microphone closed (R0001 listening scene).
            t.dialogue = bool((meta or {}).get("dialogue") or
                              (meta or {}).get("is_dialogue"))
            t.exec_id = exec_id
            t.started_at = time.time()
            t.status = C.PB_VALIDATED
            self._current = str(path)
            t.internal = False
            # MM-011: callers may omit media_type — infer it so images get
            # image-duration handling regardless of entry point.
            media_type = media_type or infer_media_type(path, meta)
            # PoC B2: predecode the embedded audio stream as a gated
            # mixer source BEFORE the player arms — the decoder
            # prebuffers while the vout comes up, then 'playing' arms
            # it (co-start). tracker.audio_tracks reflects the real
            # embedded stream, so 'silent' stays diagnosable.
            # Held-frame follow (PoC C): the outgoing clip is paused on
            # its final frame — its PCM tail must finish naturally
            # while B's first frame holds (never truncated dialogue).
            # The TransSeq drives B's arm; a mid-clip play is an
            # ordinary cut and releases A immediately.
            held_follow = bool(
                getattr(self.backend, "_holding", False)
                and self._av is not None and self._av.inst is not None
                and media_type != "image")
            # Tri-state: explicit cue/asset flag wins; unknown (manual
            # API plays, sequences) -> None -> instance default keeps
            # the safe legacy suppression.
            suppress = (meta or {}).get("dialogue")
            if suppress is None:
                suppress = (meta or {}).get("is_dialogue")
            if self._av is not None:
                if held_follow:
                    idx = getattr(self.backend, "item_index",
                                  lambda: 0)
                    self._av.attach_next(
                        str(path), media_type=media_type,
                        asset_id=asset_id, boundary=idx(), loop=loop,
                        suppress_detection=suppress, exec_id=exec_id)
                else:
                    inst = self._av.attach(
                        str(path), self._generation,
                        media_type=media_type, asset_id=asset_id,
                        loop=loop, suppress_detection=suppress,
                        exec_id=exec_id)
                t.audio_tracks = self._av.last_tracks
            else:
                t.audio_tracks = None
            log.info("play %s loop=%s media_type=%s meta=%s",
                     path, loop, media_type, meta)
            handle = self.backend.play(path, loop=loop,
                                       media_type=media_type, meta=meta)
            if t.status in (C.PB_RECEIVED, C.PB_VALIDATED):
                t.status = C.PB_STARTING
            return handle

    def play_list(self, paths, media_type=None, end_black=True,
                  exec_id=None):
        """Queued sequential transition — the PoC-C commissioned
        mechanism. All items advance inside ONE vout; each following
        item's embedded audio predecodes immediately and is early-armed
        inside the outgoing item's lead window by the AvLink TransSeq.

        Explicit opt-in surface — dynamic orchestration (director cues,
        voice triggers, interruptions) stays on play()/stop()/black();
        experiences are never flattened into playlists. The handle
        tracks the LAST item's lifecycle."""
        paths = [str(p) for p in (paths or [])]
        if not paths:
            return None
        with self._play_lock:
            self._cancel_test()
            self._generation += 1
            bp = getattr(self.backend, "begin_play", None)
            if bp:
                bp()        # epoch advances BEFORE the attach — stale
            self._surface_released = False
            self._black_shown = False
            self._end_black = bool(end_black)
            self._list_paths = paths
            t = self.tracker
            t.asset_id = None
            t.asset_name = os.path.basename(paths[0])
            t.status = C.PB_RECEIVED
            t.last_error = None
            t.loop = False
            t.on_complete = "black" if self._end_black else "hold"
            t.exec_id = exec_id
            t.started_at = time.time()
            t.status = C.PB_VALIDATED
            self._current = paths[0]
            t.internal = False
            mts = [media_type or infer_media_type(p) for p in paths]
            if self._av is not None:
                self._av.attach(paths[0], self._generation,
                                media_type=mts[0], exec_id=exec_id)
                t.audio_tracks = self._av.last_tracks
                # Memo-hit read of item 0's probed duration — before
                # attach_next evicts the single-entry probe cache.
                hint0 = _am.cached_media_duration_ms(paths[0])
                if len(paths) > 1:
                    self._av.attach_next(paths[1], media_type=mts[1],
                                         boundary=0, exec_id=exec_id)
            else:
                hint0 = None
                t.audio_tracks = None
            specs = []
            for p, mt in zip(paths, mts):
                opts = ["image-duration=-1"] if mt == "image" else []
                specs.append({"path": p, "options": opts,
                              "media_type": mt})
            if specs:
                specs[0]["dur_hint"] = hint0
            log.info("play_list %d item(s)", len(specs))
            handle = self.backend.play_list(specs)
            if t.status in (C.PB_RECEIVED, C.PB_VALIDATED):
                t.status = C.PB_STARTING
            return handle

    def stop(self):
        with self._play_lock:
            self._cancel_test()
            self._current = None
            self._list_paths = []
            self._av_release("stop")
            self.backend.stop()
            if self.tracker.status not in (C.PB_FAILED, C.PB_COMPLETED):
                self.tracker.status = C.PB_STOPPED
            log.info("playback stopped by command")

    def _play_internal(self, path):
        """System surface (black frame / test pattern): plays on the same
        persistent surface but is invisible to the playback lifecycle."""
        t = self.tracker
        t.internal = True
        self._end_black = False
        self._av_release("internal")    # internal frames carry no audio
        self._black_shown = False     # caller sets True for black surfaces
        prev_status = t.status
        self.backend.play(path, loop=True, media_type="image")
        # Preserve terminal states — Studio must still observe 'completed'
        # after the surface has already returned to black (backends set
        # ACTIVE for the internal frame; restore the outcome status).
        t.status = (prev_status if prev_status in (C.PB_COMPLETED, C.PB_FAILED)
                    else C.PB_STOPPED)
        t.position_ms = None
        t.duration_ms = None

    def _black_via_underlay(self):
        """The persistent black underlay already covers the whole surface
        — stopping content exposes pure black. Cheaper and more robust
        than decoding a black frame through the content player (and
        idempotent — a stopped surface stays black)."""
        return bool(
            self.display_cfg.get("persistent_underlay", True)
            and self.display_cfg.get("fullscreen", True)
            and getattr(self.backend, "supports_underlay_black", False))

    def black(self, _gen=None):
        """Dormant black — idempotent: an already-black surface
        acknowledges without another media cycle."""
        with self._play_lock:
            if _gen is not None and _gen != self._generation:
                # Deferred black lost the race to a new play() — its
                # generation bumped while we waited on _play_lock; never
                # paint black over a clip that already started.
                return {"black": False, "superseded": True}
            self._cancel_test()
            self._current = None
            self._list_paths = []
            self._surface_released = False
            self.tracker.asset_id = None
            self.tracker.asset_name = None
            if self._black_shown:
                return {"black": True, "surface": "underlay",
                        "idempotent": True}
            if self._black_via_underlay():
                t = self.tracker
                t.internal = True
                self._end_black = False
                self._av_release("black")
                prev = t.status
                self.backend.ensure_underlay()
                self.backend.stop()
                t.status = (prev if prev in (C.PB_COMPLETED, C.PB_FAILED)
                            else C.PB_STOPPED)
                t.position_ms = None
                t.duration_ms = None
                self._black_shown = True
                log.info("black surface via persistent underlay")
                return {"black": True, "surface": "underlay"}
            if self._ensure_black_frame():
                self._av_release("black")
                self._play_internal(self.black_frame)
                self._black_shown = True
                log.info("black surface active")
                return {"black": True, "surface": "black_frame"}
            # PNG unusable — still keep the surface up; VLC's window
            # background is black so a stopped-but-present vout is the
            # least-bad fallback, and it beats exposing the desktop.
            self.backend.stop()
            self.tracker.status = C.PB_STOPPED
            log.error("black frame unavailable — surface stopped only")
            return {"black": False, "surface": "stopped",
                    "error": "black frame asset unavailable"}

    def test_display(self, seconds=8):
        """Show a calibration pattern fullscreen, then auto-restore the black
        surface. Explicit exit: any play/black/maintenance command."""
        with self._play_lock:
            self._cancel_test()
            if self._surface_released:
                # Pattern would rebuild the vout and auto-black would then
                # break maintenance mode — refuse rather than half-apply.
                return {"tested": False,
                        "error": "surface released — exit maintenance first"}
            w, h = 600, 1024
            if self.display_size:
                w = self.display_size.get("w") or w
                h = self.display_size.get("h") or h
            try:
                self.test_frame.write_bytes(
                    dmod.calibration_pattern_png(w, h))
            except OSError as e:
                return {"tested": False, "error": str(e)}
            self._surface_released = False
            self._play_internal(self.test_frame)
            seconds = max(1, min(120, int(seconds or 8)))
            gen = self._generation
            self._test_timer = threading.Timer(
                seconds, self._restore_after_test, args=(gen,))
            self._test_timer.daemon = True
            self._test_timer.start()
            log.info("test pattern shown (%sx%s) for %ss", w, h, seconds)
            return {"tested": True, "seconds": seconds,
                    "pattern": f"{w}x{h}",
                    "display": dict(self.display_size or {})}

    def _restore_after_test(self, generation):
        if generation != self._generation:
            return  # a real play command arrived meanwhile — don't clobber it
        log.info("test pattern timeout — restoring black")
        self.black()

    def _cancel_test(self):
        if self._test_timer:
            self._test_timer.cancel()
            self._test_timer = None
        if self._black_timer:
            self._black_timer.cancel()
            self._black_timer = None

    def release_surface(self):
        """Maintenance mode — drop the video surface so the desktop shows."""
        with self._play_lock:
            self._cancel_test()
            self._current = None
            self._list_paths = []
            self._av_release("release")
            self._surface_released = True
            self._black_shown = False
            self.backend.release()
            self.tracker.status = C.PB_STOPPED
            log.info("surface released (maintenance)")

    def shutdown(self, grace_s=4.0):
        """Bounded teardown — release the surface, then poll for the
        native release to actually run on the executor. Returns True
        when the players are released inside grace; False means the
        executor is wedged (the watchdog/fatal path owns that case —
        shutdown must never block on it)."""
        self.release_surface()
        if not hasattr(self.backend, "_mp"):
            # subprocess/null backends have no persistent player —
            # release() above already terminated their children.
            return True
        deadline = time.monotonic() + max(0.5, float(grace_s))
        while time.monotonic() < deadline:
            if getattr(self.backend, "_mp", True) is None:
                return True
            time.sleep(0.1)
        log.warning("media shutdown grace expired — native release "
                    "still queued (executor wedged?)")
        return False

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
        snap = self.tracker.snapshot()
        # runtime/session identity (long-uptime AV-sync diagnostics)
        snap["playback_count"] = getattr(self.backend, "_plays", 0)
        snap["idle_since_last_play_ms"] = getattr(
            self.backend, "_idle_since_play_ms", None)
        es = getattr(self.backend, "executor_state", None)
        if es:
            snap["executor"] = es()
        if getattr(self, "_av", None) is not None:
            snap["av_link"] = self._av.snapshot()
        return snap
