"""Runtime-owned subprocess registry — the orphan-prevention backstop.

Every child process the runtime spawns (cvlc players, ffmpeg bakes,
aplay/ffmpeg audio children) registers its Popen handle here. During
shutdown, ``sweep()`` SIGTERMs all live tracked children, waits a
bounded grace, then SIGKILLs survivors — then the process can exit
without leaving an orphan holding an open file on /mnt/magicmirror.

This is the fix for the UPS-commissioning defect where stopping
``magicmirror-runtime`` orphaned a VLC process: the per-backend release
paths run under locks/executors that can wedge during service stop —
the sweep needs no lock held by playback code, it only signals PIDs it
already owns. Only tracked PIDs are ever touched; unrelated VLC/ffmpeg
processes on the host are never scanned or killed.
"""

import logging
import threading
import time

log = logging.getLogger("runtime.owned_procs")


class OwnedProcessRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._procs = {}          # pid -> (proc, label)

    def track(self, proc, label="child"):
        """Register a live Popen; returns proc for inline use. Book-
        keeping must never break the caller — key on pid when present,
        object identity otherwise."""
        if proc is not None:
            with self._lock:
                self._procs[getattr(proc, "pid", id(proc))] = \
                    (proc, label)
        return proc

    def untrack(self, proc):
        if proc is not None:
            with self._lock:
                self._procs.pop(getattr(proc, "pid", id(proc)), None)

    def sweep(self, grace_s=2.0):
        """SIGTERM all live tracked children -> bounded grace -> SIGKILL.
        Bounded total: at most ~grace_s + 1s. Returns an outcome dict
        suitable for structured event data."""
        with self._lock:
            live = [(lbl, p) for p, lbl in self._procs.values()
                    if p.poll() is None]
        if not live:
            return {"terminated": [], "killed": [], "failed": []}
        for lbl, p in live:
            try:
                p.terminate()
            except OSError:
                pass
        deadline = time.monotonic() + max(0.2, float(grace_s))
        for _lbl, p in live:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                p.wait(timeout=rem)
            except Exception:
                pass
        killed, failed = [], []
        for lbl, p in live:
            if p.poll() is not None:
                continue
            try:
                p.kill()
                killed.append(p.pid)
            except OSError as e:
                failed.append(f"{lbl}: {e}")
        # bounded reap of the SIGKILLed so no zombies trail the exit
        for _lbl, p in live:
            try:
                p.wait(timeout=0.5)
            except Exception:
                pass
        return {
            "terminated": [lbl for lbl, p in live
                           if p.poll() is not None
                           and p.pid not in killed],
            "killed": [lbl for lbl, p in live if p.pid in killed],
            "failed": failed,
        }


# Process-wide singleton — backends are constructed before a ctx exists,
# so the registry cannot be a ctx member.
REGISTRY = OwnedProcessRegistry()
