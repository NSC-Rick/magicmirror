"""Runtime lifecycle journal — crash-aware boot records for appliance mode.

The systemd supervisor restarts the process when it dies; this module
makes those restarts *legible*:

- ``.lifecycle.json`` in media_dir records a bounded history of boots —
  when each run started, when it ended, and whether the end was clean.
  A run with no recorded end was terminated abnormally (crash, SIGKILL,
  power loss) — recorded as ``unclean`` so commissioning can see it.
- ``.runtime-heartbeat`` is touched periodically while the process is
  alive. The independent black-display guard watches this file (and the
  systemd unit state) to decide whether its fallback black surface is
  needed — it survives Runtime death because it doesn't depend on the
  Runtime process.
- A PID lock file prevents a second Runtime process (e.g. a manual
  ``python -m runtime.main`` while the service is running) from
  fighting over the display and mic — the incident that produced a
  competing process previously had no such guard.

All state lives in media_dir alongside the other persisted files
(.audio.json, .speech.json, …). Nothing here blocks startup — a missing
or corrupt journal just starts a fresh one.
"""

import atexit
import json
import logging
import os
import signal
import threading
import time
from pathlib import Path

log = logging.getLogger("runtime.lifecycle")

_HISTORY_LIMIT = 60        # bounded boot records — survives thousands of restarts
_HEARTBEAT_S = 5.0         # heartbeat cadence; guard treats >45s stale as down


class Lifecycle:
    """Boot journal + heartbeat + single-instance lock."""

    def __init__(self, media_dir, version="", now=None,
                 heartbeat_s=_HEARTBEAT_S):
        self._now = now or time.time
        self._dir = Path(media_dir)
        self._journal_file = self._dir / ".lifecycle.json"
        self._heartbeat_file = self._dir / ".runtime-heartbeat"
        self._lock_file = self._dir / ".runtime.pid"
        self._version = version
        self._heartbeat_s = heartbeat_s
        self._started = self._now()
        self._ended = False
        self._hb_stop = threading.Event()
        self._hb_thread = None
        self._lock_fd = None
        self._state = {"version": version, "restarts": 0,
                       "history": []}

    # -- single-instance lock ---------------------------------------------------
    def acquire_lock(self):
        """Advisory flock on .runtime.pid — a second Runtime exits
        cleanly rather than fighting over the display/mic. Returns
        True if acquired; False means another instance holds it.
        Non-POSIX platforms (dev on Windows) skip silently."""
        try:
            import fcntl                       # POSIX only
        except ImportError:
            return True                        # dev host — no flock
        try:
            self._lock_fd = os.open(self._lock_file,
                                    os.O_RDWR | os.O_CREAT)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(self._lock_fd, 0)
            os.write(self._lock_fd, str(os.getpid()).encode())
            return True
        except OSError:
            return False

    def release_lock(self):
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    # -- boot journal -------------------------------------------------------------
    def record_boot(self):
        """Load the prior journal, classify the previous termination and
        append this boot. Returns the journal dict."""
        prev = self._load()
        history = list(prev.get("history") or [])
        last_end = prev.get("ended_at")
        last_reason = prev.get("end_reason")
        if history and not last_end:
            # previous run never recorded an exit — abnormal termination
            last_reason = "unclean (crash, SIGKILL or power loss)"
        entry = {"started_at": self._started,
                 "started_at_iso": time.strftime(
                     "%Y-%m-%dT%H:%M:%S%z",
                     time.localtime(self._started)),
                 "pid": os.getpid(),
                 "version": self._version,
                 "prev_ended_at": last_end,
                 "prev_end_reason": last_reason}
        self._state = {
            "version": self._version,
            "restarts": int(prev.get("restarts") or 0) + 1
                        if prev.get("booted") else 0,
            "booted": True,
            "started_at": entry["started_at"],
            "pid": entry["pid"],
            "last_termination": {
                "at": last_end,
                "reason": last_reason},
            "history": (history + [entry])[-_HISTORY_LIMIT:],
        }
        self._save()
        return dict(self._state)

    def mark_exit(self, reason="shutdown"):
        """Record a clean exit — atexit + signal handlers call this.
        Idempotent: first reason wins."""
        if self._ended:
            return
        self._ended = True
        self._hb_stop.set()
        state = self._load()
        state.update({
            "ended_at": self._now(),
            "ended_at_iso": time.strftime(
                "%Y-%m-%dT%H:%M:%S%z",
                time.localtime()),
            "end_reason": reason})
        # close out the current history entry
        hist = state.get("history") or []
        if hist:
            hist[-1].setdefault("ended_at", self._now())
            hist[-1].setdefault("end_reason", reason)
        self._state.update(state)
        self._save()
        self.release_lock()
        try:
            self._heartbeat_file.unlink(missing_ok=True)
        except OSError:
            pass

    # -- heartbeat -------------------------------------------------------------------
    def heartbeat_once(self):
        try:
            self._heartbeat_file.write_text(str(int(self._now())))
        except OSError:
            pass

    def start_heartbeat(self):
        if self._hb_thread:
            return
        self.heartbeat_once()
        self._hb_thread = threading.Thread(
            target=self._hb_loop, daemon=True, name="runtime-heartbeat")
        self._hb_thread.start()

    def _hb_loop(self):
        while not self._hb_stop.wait(self._heartbeat_s):
            self.heartbeat_once()

    # -- reporting ---------------------------------------------------------------------
    def status(self):
        st = dict(self._state)
        st.update({
            "uptime_s": round(self._now() - self._started, 1),
            "pid": os.getpid(),
            "heartbeat_file": str(self._heartbeat_file),
            "heartbeat_age_s": self.heartbeat_age()})
        return st

    def heartbeat_age(self):
        """Seconds since the heartbeat file was last touched — None when
        the file doesn't exist (the guard reads this to decide whether
        the Runtime is actually alive, not just the unit active)."""
        try:
            mtime = self._heartbeat_file.stat().st_mtime
            return round(time.time() - mtime, 1)
        except OSError:
            return None

    # -- persistence ---------------------------------------------------------------------
    def _load(self):
        try:
            return json.loads(self._journal_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self):
        try:
            tmp = self._journal_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2))
            tmp.replace(self._journal_file)
        except OSError:
            pass


def install_shutdown_hooks(lifecycle, shutdown_fn=None):
    """Register atexit + SIGTERM/SIGINT handlers so a clean shutdown —
    including systemd's SIGTERM — marks the journal 'clean' AND runs
    the bounded resource teardown (``shutdown_fn``, typically
    ``ctx.shutdown``). Called once from main().

    Order matters: mark_exit runs FIRST (idempotent + fast — the
    journal must record a clean termination even if teardown wedges),
    then the bounded teardown, then for signals the default handler is
    restored and the signal re-raised so normal termination proceeds."""
    def _on_exit(reason):
        lifecycle.mark_exit(reason)
        if shutdown_fn is not None:
            try:
                shutdown_fn()
            except Exception:
                log.exception("shutdown teardown failed")

    atexit.register(_on_exit, "atexit")

    def _term(signum, _frame):
        try:
            _on_exit({signal.SIGTERM: "sigterm",
                      signal.SIGINT: "sigint"}.get(signum,
                                                  f"signal {signum}"))
        finally:
            # restore default and re-raise so normal termination proceeds
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    for sig in (getattr(signal, "SIGTERM", None),
                getattr(signal, "SIGINT", None)):
        if sig is not None:
            try:
                signal.signal(sig, _term)
            except (OSError, ValueError):      # not main thread / OS
                pass
