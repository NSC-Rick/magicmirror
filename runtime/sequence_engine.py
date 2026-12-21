"""Experience sequence engine — executes deployed step lists off-thread.

Cancellable via a stop event; each step maps onto runtime operations
(playback, volume, state, black) so a sequence can never wedge the runtime.
"""

import threading
import time

from shared import constants as C


class SequenceEngine:
    def __init__(self, state_machine, media_engine, event_log, asset_manager):
        self.sm = state_machine
        self.media = media_engine
        self.log = event_log
        self.assets = asset_manager
        self.audio = None                  # late-bound — mixer is the
                                           # volume writer when present
        self._thread = None
        self._cancel = threading.Event()
        self._running_id = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def running_id(self):
        return self._running_id if self.running else None

    def set_shutdown_block(self, on):
        """System power-off pending — new sequence runs are refused."""
        self._shutdown_block = bool(on)

    def execute(self, experience):
        if getattr(self, "_shutdown_block", False):
            raise RuntimeError("system shutdown in progress")
        if self.running:
            raise RuntimeError("an experience is already running")
        self._cancel.clear()
        self._running_id = experience.get("id")
        self._thread = threading.Thread(
            target=self._run, args=(experience,), daemon=True)
        self._thread.start()

    def stop(self):
        self._cancel.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._thread = None

    # -- internals -----------------------------------------------------------

    def _run(self, experience):
        exp_id = experience.get("id")
        try:
            for i, step in enumerate(experience.get("steps", [])):
                if self._cancel.is_set():
                    self.log.log("experience_executed",
                                 f"experience {exp_id} cancelled at step {i+1}")
                    return
                self._step(i + 1, step)
        except Exception as e:
            self.log.log("runtime_error", f"sequence error: {e}",
                         severity="error")
            try:
                self.sm.force(C.STATE_ERROR, "sequence failure")
            except Exception:
                pass
        finally:
            self._running_id = None

    def _step(self, n, step):
        action = step.get("action")
        p = step.get("params", {}) or {}
        self.log.log("experience_executed", f"step {n}: {action}",
                     data={"params": p})

        if action in (C.ACTION_PLAY_VIDEO, C.ACTION_PLAY_AUDIO):
            self._play(p, loop=False,
                       media_type="video" if action == C.ACTION_PLAY_VIDEO
                       else "audio")
        elif action == C.ACTION_LOOP_MEDIA:
            self._play(p, loop=True)
        elif action == C.ACTION_WAIT:
            self._sleep(float(p.get("seconds", 0)))
        elif action == C.ACTION_SET_VOLUME:
            level = int(p.get("volume", 60))
            if self.audio:                 # mixer-owned single writer
                self.audio.set_volume(C.AUDIO_BUS_MEDIA, level,
                                      persist=False)
            else:
                self.media.set_volume(level)
        elif action == C.ACTION_SET_STATE:
            target = p.get("state")
            if self.sm.can(target):
                self.sm.transition(target, "sequence")
            else:
                self.sm.force(target, "sequence forced")
        elif action == C.ACTION_BLACK:
            self.media.black()
        elif action == C.ACTION_STOP:
            self._cancel.set()

    def _play(self, params, loop=False, media_type=None):
        asset_id = params.get("asset_id")
        path = self.assets.path_for(asset_id) if asset_id else params.get("path")
        if not path:
            self.log.log("runtime_error",
                         f"asset missing for playback: {asset_id}",
                         severity="warning")
            return
        handle = self.media.play(path, loop=loop, media_type=media_type,
                                 end_black=False)   # the engine owns shot
        # transitions — a held final frame beats a black flash between
        # steps; explicit ACTION_BLACK and dormancy still black the
        # surface on demand.
        if not loop:
            handle.wait(cancel_event=self._cancel)
        else:
            # Loop steps yield to the next step after 'loop_seconds' (default 0
            # = move on immediately, leaving the loop playing until stopped).
            self._sleep(float(params.get("loop_seconds", 0)))

    def _sleep(self, seconds):
        end = time.time() + max(0, seconds)
        while time.time() < end and not self._cancel.is_set():
            time.sleep(0.05)
