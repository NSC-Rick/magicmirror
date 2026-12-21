"""Coordinated graceful system shutdown — operator power-off (P0).

One entry point — ``SystemShutdown.request()`` — validates, marks
shutdown-pending, inhibits new experience/summoning/voice launches,
then runs the WHOLE teardown on a daemon worker so the HTTP ack is
returned long before the OS is asked to power off:

    requested -> accepted -> inhibit launches -> terminate experience
        -> ctx.shutdown (audio -> media -> children -> reports, bounded)
        -> fixed OS power-off command

The OS command is a FIXED argv list — no user input reaches it — and
``sudo -n`` means it fails fast rather than prompting when the sudoers
grant is missing. If the OS request fails the failure is recorded
loudly; shutdown is never reported as having succeeded.
"""

import logging
import subprocess
import threading
import time

log = logging.getLogger("runtime.system_shutdown")

# Fixed, narrowly-authorized power-off — the ONLY argument is -h now.
# Deployment grants exactly this via sudoers (see docs/deploy notes):
#   pi ALL=(root) NOPASSWD: /sbin/shutdown -h now
POWEROFF_CMD = ["/usr/bin/sudo", "-n", "/sbin/shutdown", "-h", "now"]


class SystemShutdown:
    def __init__(self, ctx, poweroff_cmd=None, ack_grace_s=1.5,
                 teardown_budget_s=12.0, poweroff_timeout_s=15.0):
        self._ctx = ctx
        self._lock = threading.Lock()
        self._pending = False
        self._requested = None          # {reason, source, ts}
        self._stage = None
        self._os_error = None
        self._poweroff_cmd = list(poweroff_cmd or POWEROFF_CMD)
        self._ack_grace = float(ack_grace_s)
        self._budget = float(teardown_budget_s)
        self._poweroff_timeout = float(poweroff_timeout_s)

    # -- introspection ------------------------------------------------------

    @property
    def pending(self):
        return self._pending

    def snapshot(self):
        with self._lock:
            return {"pending": self._pending,
                    "requested": self._requested,
                    "stage": self._stage,
                    "os_error": self._os_error}

    # -- request ------------------------------------------------------------

    def request(self, reason="operator request", source="api"):
        """Idempotent: a second call while pending reports the in-flight
        request rather than starting a second teardown."""
        with self._lock:
            if self._pending:
                return {"accepted": False, "already_pending": True,
                        "requested": self._requested}
            self._pending = True
            self._requested = {"reason": reason, "source": source,
                               "ts": round(time.time(), 3)}
            self._stage = "requested"
        self._ctx.events.log(
            "shutdown_requested",
            f"system shutdown requested ({source}): {reason}",
            device_id=self._ctx.config.device_id,
            data={"reason": reason, "source": source})
        # inhibit new experiences / summoning / voice immediately —
        # engines reject launches from this point on
        for obj, meth in ((self._ctx.director, "set_shutdown_block"),
                          (self._ctx.sequences, "set_shutdown_block")):
            try:
                getattr(obj, meth, lambda on: None)(True)
            except Exception as e:
                log.warning("shutdown inhibit on %s failed: %s",
                            type(obj).__name__, e)
        threading.Thread(target=self._run, daemon=True,
                         name="system-shutdown").start()
        return {"accepted": True, "requested": self._requested}

    # -- worker --------------------------------------------------------------

    def _run(self):
        ctx = self._ctx
        ev = ctx.events.log
        ev("shutdown_accepted", "shutdown sequence started",
           device_id=ctx.config.device_id)
        # HTTP ack must land before the OS can terminate the runtime —
        # the whole teardown happens on this thread, after a grace.
        time.sleep(self._ack_grace)

        self._stage = "terminate_experience"
        try:
            ctx.sequences.stop()
            ctx.director.abort("system shutdown")
            ev("shutdown_experience_terminated",
               "active experience terminated", severity="info")
        except Exception as e:
            ev("shutdown_experience_terminated",
               f"experience termination failed (continuing): {e}",
               severity="warning")

        self._stage = "teardown"
        try:
            results = ctx.shutdown(budget_s=self._budget) or {}
        except Exception as e:
            results = {}
            log.warning("shutdown: ctx teardown raised: %s", e)
        self._report_cleanup(results, ev)

        self._stage = "poweroff"
        rc, detail = self._poweroff()
        if rc == 0:
            ev("os_shutdown_requested",
               f"operating system power-off issued: {detail}",
               device_id=ctx.config.device_id,
               data={"command": "shutdown -h now"})
            self._stage = "done"
        else:
            self._os_error = detail
            ev("os_shutdown_failed",
               f"operating system power-off failed: {detail}",
               severity="error",
               device_id=ctx.config.device_id,
               data={"returncode": rc})
            self._stage = "failed"

    def _report_cleanup(self, results, ev):
        play_parts = ("audio", "media", "owned_children")
        play_bad = {k: v for k, v in results.items()
                    if k in play_parts and v != "ok"}
        rep = results.get("reports")
        if play_bad:
            ev("playback_cleanup",
               f"playback cleanup incomplete: {play_bad}",
               severity="warning", data={"steps": results})
        else:
            ev("playback_cleanup", "playback processes cleaned up",
               data={"steps": results})
        if rep in (None, "ok"):
            ev("report_flush", "run reports flushed",
               data={"result": rep or "not_run"})
        else:
            ev("report_flush", f"run report flush: {rep}",
               severity="warning", data={"result": rep})

    def _poweroff(self):
        """Run the fixed power-off argv. Returns (returncode, detail).
        -n means sudo never prompts — a missing grant fails fast."""
        try:
            r = subprocess.run(
                self._poweroff_cmd, capture_output=True, text=True,
                stdin=subprocess.DEVNULL,
                timeout=self._poweroff_timeout)
            return r.returncode, (r.stderr or r.stdout or "").strip()[:300] \
                or f"rc={r.returncode}"
        except FileNotFoundError as e:
            return 127, f"command unavailable: {e}"
        except subprocess.TimeoutExpired:
            return 124, "power-off command timed out"
        except OSError as e:
            return 126, str(e)
