"""Execution Run Reports — observability recorder + persistence (v0.10).

An ExecutionRecorder subscribes to the EventManager stream (the single
funnel every subsystem already publishes through) and assembles one
canonical record per execution — directed experiences, manual playback,
standalone audio, voice-activation attempts and guest-interaction
sessions. Records persist incrementally under <media_dir>/reports/ so a
crash loses at most a flush interval of evidence; orphans are recovered
on the next boot as 'interrupted'.

Guardrails honored here:
  * on_event() runs on producer threads — O(1) dict appends only; no
    I/O, no blocking, no subsystem locks
  * the writer + sampler are dedicated daemon threads
  * persistence failure degrades to in-memory records, never raises
  * nothing in this module owns playback, mixing or capture decisions
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from shared import constants as C
from shared.execution_report import (
    EXECUTION_REPORT_SCHEMA_VERSION, blank_report, derive_warnings,
    journal_event, new_run_id, resource_summary, summary, validate_report)
from . import diagnostics

log = logging.getLogger("runtime.reporting")

REPORTING_DEFAULTS = {
    "enabled": True,
    "context_s": 30,              # pre/post event window
    "sample_interval_s": 5.0,     # resource sampler cadence
    "flush_interval_s": 2.0,      # partial-persist cadence
    "max_events_per_exec": 5000,
    "retention_reports": 200,
    "max_storage_mb": 256,
    "environment_cache_s": 120,
    "max_open_s": 900,            # stale open → interrupted
    "transcript_mode": "full",    # full | redacted | none
    "verify_delay_s": 1.5,        # termination vs verified-cleanup gap
}

_SENSITIVE = ("token", "password", "secret", "passwd", "apikey",
              "api_key", "authorization", "credential")


def summary_matches(row, filters):
    """One filter predicate for every list source (store index,
    in-memory history, open records) — a filtered listing must not
    leak unfiltered rows from the merge paths."""
    f = filters or {}
    for k in ("type", "outcome", "experience_id", "device_id"):
        if f.get(k) and row.get(k) != f[k]:
            return False
    if f.get("since") and \
            (row.get("started_at") or "") < f["since"]:
        return False
    return True


def _redact(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if any(
            s in str(k).lower() for s in _SENSITIVE)
            else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _flatten(d, prefix=""):
    out = {}
    for k, v in (d or {}).items():
        key = f"{prefix}{k}" if not prefix else f"{prefix}.{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


# ---------------------------------------------------------------- build info
_BUILD_INFO = None

# Process-start clock pair — the wall-vs-monotonic divergence below is
# the observational clock-skew signal for the long-uptime AV-sync
# investigation (NTP steps and suspend/resume show up here; note this
# cannot measure drift *inside* CLOCK_MONOTONIC itself).
_CLOCK_T0_MONO = time.monotonic()
_CLOCK_T0_WALL = time.time()


def clock_probe():
    """Wall-vs-monotonic divergence since process start, ms. Positive =
    wall clock ran ahead of monotonic (NTP step forward / suspend);
    negative = wall stepped back."""
    dm = time.monotonic() - _CLOCK_T0_MONO
    dw = time.time() - _CLOCK_T0_WALL
    return {"uptime_s": round(dm, 1),
            "wall_minus_mono_ms": round((dw - dm) * 1e3, 1)}


def build_info():
    """Runtime version + git provenance — probed ONCE per process (a
    bounded subprocess at startup, never on an execution path)."""
    global _BUILD_INFO
    if _BUILD_INFO is not None:
        return dict(_BUILD_INFO)
    repo = Path(__file__).resolve().parent.parent
    commit = os.environ.get("MM_GIT_COMMIT")
    dirty = None
    if not commit:
        try:
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo,
                capture_output=True, text=True, timeout=5
            ).stdout.strip() or None
        except Exception:
            commit = None
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            dirty = bool(r.stdout.strip())
    except Exception:
        pass
    _BUILD_INFO = {
        "name": C.RUNTIME_NAME, "version": C.VERSION,
        "git_commit": commit, "git_dirty": dirty,
        "python": sys.version.split()[0],
    }
    return dict(_BUILD_INFO)


def _cmd_version(cmd, timeout=4):
    """First line of `cmd --version`-style output, or None."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout).stdout
        return (out.splitlines() or [None])[0]
    except Exception:
        return None


def usb_devices():
    """Bounded /sys walk — no lsusb dependency. [{id, vendor, product,
    name}] ; None where sysfs is absent (Windows dev)."""
    base = Path("/sys/bus/usb/devices")
    if not base.exists():
        return None
    out = []
    try:
        for d in sorted(base.iterdir()):
            vid = (d / "idVendor")
            if not vid.exists():
                continue
            def _rd(name):
                try:
                    return (d / name).read_text().strip()
                except OSError:
                    return None
            out.append({
                "path": d.name,
                "vendor": _rd("idVendor"),
                "product": _rd("idProduct"),
                "manufacturer": _rd("manufacturer"),
                "name": _rd("product"),
                "serial": _rd("serial"),
            })
    except OSError:
        return None
    return out


# ------------------------------------------------------------------- store
class ReportStore:
    """Bounded on-disk report persistence.

    Layout under <media_dir>/reports/:
        <exec>.open.json — live partial, atomically rewritten
        <exec>.json      — finalized record
        index.json       — {run_seq, reports: [summary...]}
    """

    def __init__(self, media_dir, max_reports=200, max_bytes=None):
        self.dir = Path(media_dir) / "reports"
        self.max_reports = int(max_reports)
        self.max_bytes = int(max_bytes if max_bytes is not None
                             else 256 * 1024 * 1024)
        self._lock = threading.Lock()
        self.dir.mkdir(parents=True, exist_ok=True)

    # -- paths/io -----------------------------------------------------
    @staticmethod
    def _fname(exec_id):
        """Filesystem-safe record name — exec ids like 'aud:a0102' carry
        characters Windows forbids in filenames."""
        return re.sub(r"[^\w.-]", "_", str(exec_id))

    def _final(self, exec_id):
        return self.dir / f"{self._fname(exec_id)}.json"

    def _open(self, exec_id):
        return self.dir / f"{self._fname(exec_id)}.open.json"

    def _write(self, path, obj):
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2, default=str))
        tmp.replace(path)

    def save_open(self, rep):
        with self._lock:
            self._write(self._open(rep["execution"]["id"]), rep)

    def finalize(self, rep):
        """Write the final record, drop the partial, index + evict."""
        with self._lock:
            exec_id = rep["execution"]["id"]
            self._write(self._final(exec_id), rep)
            self._open(exec_id).unlink(missing_ok=True)
            idx = self._load_index()
            idx["reports"] = [s for s in idx.get("reports", [])
                              if s.get("id") != exec_id]
            idx["reports"].append(summary(rep))
            idx["reports"] = idx["reports"][-500:]
            self._write(self.dir / "index.json", idx)
            self._evict()

    def update(self, rep):
        """Rewrite an existing finalized record in place — index order
        and retention are unchanged. No-op if the record was already
        evicted or never finalized (never resurrects)."""
        with self._lock:
            exec_id = rep["execution"]["id"]
            if not self._final(exec_id).exists():
                return False
            self._write(self._final(exec_id), rep)
            idx = self._load_index()
            for i, s in enumerate(idx.get("reports", [])):
                if s.get("id") == exec_id:
                    idx["reports"][i] = summary(rep)
                    break
            self._write(self.dir / "index.json", idx)
            self._evict()
            return True

    def annotate(self, exec_id, obs):
        """Append an operator observation inside the authoritative
        record (open or finalized)."""
        with self._lock:
            rep = self.get(exec_id)
            if rep is None:
                return None
            obs = dict(obs)
            obs.setdefault("at",
                           datetime.now(timezone.utc).isoformat())
            rep.setdefault("observations", []).append(obs)
            rec = obs.get("recording_reference") or \
                obs.get("recording_notes")
            if rec:
                rep.setdefault("recording", {})
                if obs.get("recording_reference"):
                    rep["recording"]["reference"] = \
                        obs["recording_reference"]
                if obs.get("recording_notes"):
                    rep["recording"]["notes"] = \
                        obs["recording_notes"]
            if self._final(exec_id).exists():
                self._write(self._final(exec_id), rep)
            else:
                self._write(self._open(exec_id), rep)
            # refresh index summary (acceptance roll-up)
            if self._final(exec_id).exists():
                idx = self._load_index()
                for i, s in enumerate(idx.get("reports", [])):
                    if s.get("id") == exec_id:
                        idx["reports"][i] = summary(rep)
                self._write(self.dir / "index.json", idx)
            return rep

    # -- read ---------------------------------------------------------
    def get(self, exec_id):
        for p in (self._final(exec_id), self._open(exec_id)):
            if p.exists():
                try:
                    return json.loads(p.read_text())
                except (OSError, ValueError):
                    continue
        return None

    def _load_index(self):
        try:
            return json.loads(
                (self.dir / "index.json").read_text())
        except (OSError, ValueError):
            return {"run_seq": 0, "reports": []}

    def next_run_seq(self):
        with self._lock:
            idx = self._load_index()
            idx["run_seq"] = int(idx.get("run_seq", 0)) + 1
            self._write(self.dir / "index.json", idx)
            return idx["run_seq"]

    def list(self, filters=None):
        """Finalized summaries + any open partials (status
        in_progress). filters: type, outcome, experience_id, device_id,
        since (ISO), limit."""
        idx = self._load_index()
        rows = list(idx.get("reports") or [])
        # partials not yet finalized surface as in_progress
        known = {r["id"] for r in rows}
        for p in self.dir.glob("*.open.json"):
            rid = p.name[:-len(".open.json")]
            if rid in known:
                continue
            rep = self.get(rid)
            if rep:
                rows.append(summary(rep))
        f = filters or {}
        rows = [r for r in rows if summary_matches(r, f)]
        rows.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        lim = int(f.get("limit") or 200)
        return rows[:lim]

    def delete(self, exec_id):
        with self._lock:
            found = False
            for p in (self._final(exec_id), self._open(exec_id)):
                if p.exists():
                    p.unlink()
                    found = True
            idx = self._load_index()
            idx["reports"] = [s for s in idx.get("reports", [])
                              if s.get("id") != exec_id]
            self._write(self.dir / "index.json", idx)
            return found

    def _evict(self):
        """Retention: oldest finalized records beyond count/byte caps.
        Oldest is determined by index insertion order (run order) —
        file mtimes tie under rapid writes on some filesystems."""
        try:
            files = {p.name: p for p in self.dir.glob("*.json")
                     if p.name != "index.json" and
                     not p.name.endswith(".open.json")}
            total = sum(p.stat().st_size for p in files.values())
        except OSError:
            return
        idx = self._load_index()
        order = [self._final(s.get("id")).name
                 for s in idx.get("reports", []) if s.get("id")]
        order += sorted(n for n in files if n not in set(order))
        removed = set()
        for name in order:
            if len(files) - len(removed) <= self.max_reports and \
                    total <= self.max_bytes:
                break
            victim = files.get(name)
            if victim is None:
                continue
            try:
                total -= victim.stat().st_size
                victim.unlink()
                removed.add(name[:-5])
            except OSError:
                break
        if removed:
            idx["reports"] = [s for s in idx.get("reports", [])
                              if s.get("id") not in removed]
            self._write(self.dir / "index.json", idx)

    def recover(self):
        """Boot-time: orphan .open.json files are executions the process
        never finished — finalize them as interrupted, preserving every
        captured byte."""
        recovered = []
        for p in self.dir.glob("*.open.json"):
            try:
                rep = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            rep["status"] = "interrupted"
            ex = rep.setdefault("execution", {})
            if not ex.get("outcome"):
                ex["outcome"] = "interrupted"
            ex["termination_reason"] = (
                ex.get("termination_reason")
                or "runtime terminated before finalization "
                   "(recovered partial)")
            rep.setdefault("telemetry", {})["recovered"] = True
            rep["warnings"] = derive_warnings(rep) + [
                "execution interrupted — partial evidence recovered"]
            try:
                self.finalize(rep)
                recovered.append(ex.get("id"))
            except OSError:
                pass
        return recovered


# --------------------------------------------------------------- recorder
class _Exec:
    """Live per-execution accumulation state."""

    def __init__(self, rep, kind, match, terminal):
        self.rep = rep
        self.kind = kind
        self._match = match          # entry -> bool: execution-owned
        self._terminal = terminal    # entry -> bool: closes the record
        self.t0_mono = time.monotonic()
        self.dirty = False
        self.needs_init = False
        self.cues = {}
        self.scenes_open = {}
        self.isession = None
        self.closed_at = None

    def owns(self, entry):
        try:
            return bool(self._match(entry))
        except Exception:
            return False

    def is_terminal(self, entry):
        try:
            return bool(self._terminal(entry))
        except Exception:
            return False


class ExecutionRecorder:
    """EventManager listener → canonical execution records.

    providers (zero-arg callables, resolved lazily so engines may init
    after the recorder):
      config()        -> {"effective","sources","overrides"}
      environment()   -> env snapshot dict
      final_state()   -> subsystem state reconciliation input
      av()            -> AvLink snapshot or None
      audio()         -> audio engine snapshot or None
      definition(id)  -> deployed definition or None
      assets(defn)    -> asset manifest list
      simulated()     -> bool
      device_id()     -> str
      character_id()  -> str|None
      uptime()        -> seconds
    """

    def __init__(self, store=None, config=None, providers=None,
                 events=None, now=None):
        self.cfg = dict(REPORTING_DEFAULTS, **(config or {}))
        self.store = store
        self.providers = dict(providers or {})
        self._now = now or time.time
        self._enabled = bool(self.cfg.get("enabled", True))
        self._open = {}                  # key -> _Exec
        self._open_order = []
        self._closing = []               # [(key, rec, entry)] for writer
        self.finalized = {}              # store=None keeps last records
        self._history = []               # recent finalized summaries
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()   # close/events needing prompt drain
        self._writer = None
        self._sampler = None
        self._run_seq = 0
        self._dropped_total = 0
        if events is not None:
            events.add_listener(self.on_event)
        self._events_ref = events
        self._context_ring = []          # [(t_mono, entry)] bounded
        if self._enabled:
            self._writer = threading.Thread(
                target=self._writer_loop, daemon=True,
                name="run-report-writer")
            self._writer.start()
            self._sampler = threading.Thread(
                target=self._sampler_loop, daemon=True,
                name="run-report-sampler")
            self._sampler.start()

    # ----------------------------------------------------------- providers
    def _prov(self, name, *args):
        fn = self.providers.get(name)
        if fn is None:
            return None
        try:
            return fn(*args)
        except Exception:
            return None

    # ------------------------------------------------------------- events
    def on_event(self, entry):
        """EventManager listener — O(1) bounded work, never blocks, never
        does I/O. Shell creation, journaling and close-marking happen
        here; provider snapshots and persistence are deferred to the
        writer thread (_drain)."""
        if not self._enabled:
            return
        t_mono = entry.get("t_mono", time.monotonic())
        with self._lock:
            self._context_ring.append((t_mono, entry))
            if len(self._context_ring) > 4000:
                del self._context_ring[:2000]
            opener = self._open_detector(entry)
            if opener is not None:
                self._spawn(opener, entry)
            for key, ex in list(self._open.items()):
                owned = ex.owns(entry)
                self._journal(ex, entry, owned)
                if owned:
                    self._collect(ex, entry)
                if ex.is_terminal(entry):
                    self._mark_close(key, ex, entry)

    # -- open detection ------------------------------------------------
    def _open_detector(self, entry):
        etype = entry.get("event_type")
        d = entry.get("data") or {}
        if etype == "experience_started" and d.get("exec_id"):
            eid = d["exec_id"]
            if eid in self._open:
                return None
            corr = entry.get("correlation_id")
            return {
                "key": f"exec:{eid}", "kind": "directed_experience",
                "exec_id": eid,
                "trigger": d.get("trigger") or {},
                "experience": {"id": d.get("exp_id"),
                               "name": d.get("exp_name"),
                               "version": d.get("version")},
                "definition_hash": d.get("definition_hash"),
                "match": lambda e, eid=eid, corr=corr: (
                    (e.get("data") or {}).get("exec_id") == eid
                    or (corr and e.get("correlation_id") == corr)),
                "terminal": lambda e, eid=eid: (
                    e.get("event_type") in (
                        "experience_completed", "experience_aborted",
                        "experience_faulted")
                    and (e.get("data") or {}).get("exec_id") == eid),
            }
        if etype == "playback_started" and not d.get("internal") and \
                not d.get("exec_id"):
            if any(k.startswith("pb:") for k in self._open):
                return None          # one video surface — a second
                                     # playback_started is the backend
                                     # advisory echo of the same play,
                                     # not a new execution
            key = f"pb:{entry.get('seq')}"
            return {
                "key": key, "kind": "manual_playback",
                "exec_id": key,
                "trigger": {"kind": "manual", "source": "playback"},
                "media_key": True,
                # exec-isolation: a directed execution's media events
                # carry its exec_id — they belong to ITS record; a
                # manual playback owns only unattributed media events,
                # else a next run's playback_* would join this record
                # (R0093–R0096 structured-entry leakage)
                "match": lambda e: (
                    not (e.get("data") or {}).get("exec_id")
                    and (
                        (e.get("event_type") or "")
                        .startswith("playback_")
                        or (e.get("event_type") or "")
                        .startswith("media.")
                        # embedded media audio belongs to the open
                        # playback — one video surface => at most one
                        # embedded stream
                        or ((e.get("data") or {}).get("embedded")
                            and (e.get("event_type") or "")
                            .startswith("audio_")))),
                "terminal": lambda e: e.get("event_type") in (
                    "playback_completed", "playback_stopped",
                    "playback_failed"),
            }
        if etype == "audio_started" and not d.get("exec_id") and \
                not d.get("embedded") and d.get("instance"):
            iid = d["instance"]
            key = f"aud:{iid}"
            return {
                "key": key, "kind": "audio_playback", "exec_id": key,
                "trigger": {"kind": "manual", "source": "audio"},
                "match": lambda e, iid=iid:
                    (e.get("data") or {}).get("instance") == iid,
                "terminal": lambda e, iid=iid:
                    e.get("event_type") in (
                        "audio_completed", "audio_failed",
                        "audio_stopped")
                    and (e.get("data") or {}).get("instance") == iid,
            }
        if etype == "interaction.armed" and not d.get("exec_id"):
            sess = d.get("session")
            if sess is None:
                return None
            key = f"itx:{sess}"
            return {
                "key": key, "kind": "interaction_test",
                "exec_id": key,
                "trigger": {"kind": "manual", "source": "interaction"},
                "match": lambda e, sess=sess: (
                    (e.get("data") or {}).get("session") == sess
                    and (e.get("event_type") or "")
                    .startswith("interaction.")),
                "terminal": lambda e, sess=sess:
                    e.get("event_type") in (
                        "interaction.classified",
                        "interaction.response_complete",
                        "interaction.unrecognized",
                        "interaction.timeout",
                        "interaction.cancelled",
                        "interaction.error")
                    and (e.get("data") or {}).get("session") == sess,
            }
        if etype in ("speech.activation.matched",
                     "speech.activation.rejected"):
            key = f"act:{entry.get('seq')}"
            return {
                "key": key, "kind": "voice_activation",
                "exec_id": key,
                "trigger": {"kind": "voice_activation",
                            "source": d.get("rule_id")},
                "match": lambda e: e is entry,
                "terminal": lambda e: e is entry,
            }
        return None

    # -- record lifecycle ------------------------------------------------
    def _spawn(self, opener, entry):
        """Create the record shell — pure in-memory, safe on the event
        path (caller holds _lock). Provider snapshots, run-id
        allocation and the first flush are deferred to _init_record on
        the writer thread."""
        key = opener["key"]
        if key in self._open:
            return self._open[key]
        rep = blank_report(opener["exec_id"], "", opener["kind"])
        ex = rep["execution"]
        ex["run_id"] = None           # assigned by _init_record
        ex["started_at"] = entry.get("timestamp")
        ex["trigger"] = {
            "kind": (opener.get("trigger") or {}).get("kind", "unknown"),
            "source": (opener.get("trigger") or {}).get("source")}
        trig = opener.get("trigger") or {}
        if trig.get("sequence"):
            # summoning-sequence invocation — arc position/revision
            # rides the trigger block; absent on ordinary activations
            ex["trigger"]["sequence"] = trig["sequence"]
        if trig.get("theatrical"):
            ex["trigger"]["theatrical"] = True
        if opener.get("experience"):
            ex["experience"] = opener["experience"]
        ex["definition_hash"] = opener.get("definition_hash")
        rep["provenance"]["runtime"] = build_info()  # cached after boot
        rep["privacy"]["transcript_mode"] = self.cfg["transcript_mode"]
        rep["telemetry"]["journal_cap"] = self.cfg["max_events_per_exec"]

        rec = _Exec(rep, opener["kind"], opener["match"],
                    opener["terminal"])
        rec.t0_mono = entry.get("t_mono", time.monotonic())
        rec.needs_init = True
        rep["_rec"] = rec          # authoritative lifecycle events that
                                   # land post-close are still reconciled
                                   # through _collect (session ends,
                                   # scene exits) — _clean strips it
        self._open[key] = rec
        self._open_order.append(key)
        # pre-context window — bounded look-back (context, not owned)
        for tm, ev in list(self._context_ring)[-1500:]:
            if ev is entry:
                continue
            if rec.t0_mono - tm <= float(self.cfg["context_s"]):
                self._journal(rec, ev, owned=False)
        return rec

    def _init_record(self, rec):
        """Writer thread: fill the deferred identity/provenance/config/
        environment/definition snapshots (file + subprocess + lock work
        stays off producer threads)."""
        rep = rec.rep
        ex = rep["execution"]
        try:
            if self.store:
                ex["run_id"] = new_run_id(self.store.next_run_seq())
            else:
                ex["run_id"] = new_run_id(self._next_seq())
        except Exception:
            ex["run_id"] = None
        ex["device_id"] = self._prov("device_id")
        sb = self._prov("studio_build")
        if sb:
            rep["provenance"]["studio"] = sb
        ex["character_id"] = self._prov("character_id")
        ex["runtime_uptime_s"] = self._prov("uptime")
        ex["simulated"] = bool(self._prov("simulated"))
        kind_override = self._prov("exec_kind")
        if kind_override and rec.kind == "directed_experience":
            ex["type"] = kind_override      # simulated → 'rehearsal'
        cfg = self._prov("config")
        if cfg:
            rep["configuration"] = cfg
        env = self._prov("environment")
        if env:
            rep["environment"] = env
        # exec-scoped attribution: mixer stats are cumulative since
        # boot — the start/end pair makes this execution's share
        # computable (underruns, frames) instead of leaking history
        mst = self._prov("mixer_stats")
        if mst:
            rep["audio"]["mixer_stats_start"] = mst
            # sampling happens deferred on the writer thread — stamp
            # the actual sample point so the start↔end delta window is
            # explicit, not implied as exec boundaries
            rep["audio"]["mixer_stats_start_elapsed_ms"] = round(
                (time.monotonic() - rec.t0_mono) * 1000)
        # zero the mixer's per-execution queue maxima — a run's queue
        # evidence covers ITS window; lifetime maxima stay separate
        try:
            self._prov("mixer_window_reset")
        except Exception:
            pass
        if rec.kind in ("directed_experience", "rehearsal"):
            dfn = self._prov("definition",
                             (ex.get("experience") or {}).get("id"))
            if dfn:
                rep["definition"] = dfn
                rep["assets"] = self._prov("assets", dfn) or []

    def _next_seq(self):
        self._run_seq += 1
        return self._run_seq

    def _journal(self, rec, entry, owned):
        rep = rec.rep
        cap = int(self.cfg["max_events_per_exec"])
        if len(rep["events"]) >= cap:
            rep["telemetry"]["events_dropped"] += 1
            self._dropped_total += 1
            return
        elapsed = round((entry.get("t_mono", rec.t0_mono)
                         - rec.t0_mono) * 1000)
        je = journal_event(
            entry, elapsed_ms=elapsed,
            scope="execution" if owned else "context")
        if not owned:
            ev_eid = (entry.get("data") or {}).get("exec_id")
            rep_eid = rep["execution"].get("exec_id") or \
                rep["execution"].get("id")
            if ev_eid and ev_eid != rep_eid:
                # another execution's event captured for context —
                # flagged so it's never read as this run's work
                je["foreign_execution"] = ev_eid
        rep["events"].append(je)
        rec.dirty = True

    # -- incremental structured collection --------------------------------
    def _collect(self, rec, entry):
        rep = rec.rep
        t = entry.get("event_type")
        d = entry.get("data") or {}
        elapsed = round((entry.get("t_mono", rec.t0_mono)
                         - rec.t0_mono) * 1000)

        if t == "scene_entered":
            sid = d.get("scene_id")
            srec = {"scene_id": sid,
                    "name": d.get("name"),
                    "stage": d.get("stage"),
                    "entered_elapsed_ms": elapsed,
                    "expected_duration_s": d.get("expected_duration_s"),
                    "reason": d.get("reason"),
                    "gen": d.get("gen"),
                    "exited_elapsed_ms": None,
                    "actual_duration_s": None,
                    "outcome": "open",
                    "destination": None}
            rec.scenes_open[sid] = srec
            rep["timeline"]["scenes"].append(srec)
        elif t == "scene_completed":
            sid = d.get("scene_id")
            srec = rec.scenes_open.get(sid) or \
                (rep["timeline"]["scenes"][-1]
                 if rep["timeline"]["scenes"] else None)
            if srec is not None:
                srec["exited_elapsed_ms"] = elapsed
                srec["actual_duration_s"] = d.get("duration_s")
                srec["outcome"] = d.get("outcome") or "completed"
                srec["destination"] = d.get("to") or d.get("destination")
        elif t == "scene_transition":
            sid = d.get("scene_id") or d.get("from")
            srec = rec.scenes_open.get(sid)
            if srec is not None:
                srec["destination"] = d.get("to_scene") or d.get("to")
        elif t == "transition_evaluated":
            rep["decisions"].append({
                "elapsed_ms": elapsed,
                "event": d.get("event"),
                "event_source": d.get("event_source"),
                "scene_id": d.get("scene_id"),
                "candidates": d.get("candidates") or [],
                "selected": d.get("selected"),
                "context": d.get("context") or {},
                "director_state": d.get("director_state"),
            })
        elif t == "event_rejected":
            rep.setdefault("rejected_events", []).append({
                "elapsed_ms": elapsed, "type": d.get("event_type"),
                "reason": d.get("reason"),
                "event_source": d.get("event_source")})
        elif t == "cue_started":
            cid = d.get("cue_id")
            if cid:
                cue = rec.cues.setdefault(cid, {
                    "cue_id": cid, "type": d.get("cue"),
                    "subsystem": d.get("subsystem"),
                    "correlation": entry.get("correlation_id"),
                    "attempts": 0, "status": "dispatched",
                    "trigger": d.get("trigger"),
                    "resource": d.get("resource"),
                    "eligible_at_ms": d.get("eligible_at_ms"),
                    "dispatched_at_ms": elapsed,
                    "dispatch_lag_ms": d.get("dispatch_lag_ms"),
                    "ack": None, "ack_info": None,
                    "started_observed_ms": None,
                    "completed_at_ms": None,
                    "completion_policy": d.get("completion"),
                    "reason": d.get("reason")})
                cue["attempts"] = max(cue["attempts"],
                                      d.get("attempt") or 0)
                if d.get("ack") is not None:
                    cue["ack"] = d.get("ack")
                    cue["ack_info"] = d.get("info")
            rep["timeline"]["cues"] = list(rec.cues.values())
        elif t == "cue_dispatched":
            cid = d.get("cue_id")
            cue = rec.cues.get(cid)
            if cue is not None:
                cue["ack"] = bool(d.get("ack"))
                cue["ack_info"] = d.get("info")
                cue["ack_at_ms"] = elapsed
        elif t in ("cue_completed", "cue_failed"):
            cid = d.get("cue_id")
            cue = rec.cues.get(cid)
            if cue is not None:
                cue["status"] = ("completed" if t == "cue_completed"
                                 else "failed")
                cue["completed_at_ms"] = elapsed
                cue["reason"] = d.get("reason") or cue.get("reason")
                cue["completion_policy"] = d.get("completion") or \
                    cue.get("completion_policy")
                cue["exec_ms"] = d.get("exec_ms")
                if d.get("cancelled"):
                    cue["status"] = "cancelled"
        elif t.startswith("media.") or t.startswith("playback_"):
            rep["media"]["events"].append({
                "elapsed_ms": elapsed, "type": t,
                "status": d.get("status"),
                "asset": d.get("asset_name") or d.get("asset_id"),
                "data": {k: v for k, v in d.items()
                         if k not in ("exec_id",)}})
            if t in ("playback_started", "media.loop_boundary",
                     "media.identity_mismatch"):
                # requested-vs-observed item identity, per transition —
                # an advisory label is never presented as proof of
                # native item ownership (R0073–R0077)
                rep["media"].setdefault("item_transitions", []).append(
                    {"elapsed_ms": elapsed, "type": t,
                     "item_index": d.get("item_index"),
                     "expected_item": d.get("expected_item"),
                     "observed_item": d.get("observed_item"),
                     "gen": d.get("gen"),
                     "loop": d.get("loop"),
                     "playback_mode": d.get("playback_mode"),
                     "vout_mapped": d.get("vout_mapped"),
                     "mismatch_ms": d.get("mismatch_ms")})
        elif t.startswith("audio_"):
            rep["audio"]["events"].append({
                "elapsed_ms": elapsed, "type": t,
                "instance": d.get("instance"), "bus": d.get("bus"),
                "exec_id": d.get("exec_id"), "data": d})
        elif t.startswith("interaction.calibration_"):
            # ambient-calibration evidence (P1a) — session is None; a
            # dedicated structured section records start, attempts,
            # quality, outcome and mode restoration (R0103 follow-up)
            cal = rep.get("calibration")
            if cal is None:
                cal = {"id": d.get("calibration_id"),
                       "attempts": [], "events": []}
                rep["calibration"] = cal
            cal["events"].append({"elapsed_ms": elapsed, "type": t,
                                  "data": d})
            if t == "interaction.calibration_started":
                cal["started_ms"] = elapsed
                cal["prev_ambient_dbfs"] = d.get("prev_ambient_dbfs")
                cal["observe_s"] = d.get("observe_s")
                cal["timeout_s"] = d.get("timeout_s")
                cal["attempts_planned"] = d.get("attempts_planned")
            elif t == "interaction.calibration_retry":
                cal["attempts"].append(
                    {"attempt": d.get("attempt"),
                     "reject_reason": d.get("reject_reason"),
                     "quality": {k: d.get(k) for k in
                                ("samples", "peak_dbfs", "spread_db",
                                 "contaminated_ms", "suppressed_ms")}})
            elif t in ("interaction.calibration_completed",
                       "interaction.calibration_failed",
                       "interaction.calibration_cancelled"):
                cal["outcome"] = d.get("outcome") or \
                    t.rsplit("_", 1)[1]
                cal["ended_ms"] = elapsed
                cal["ambient_dbfs"] = d.get("ambient_dbfs")
                cal["ambient_retained"] = d.get("ambient_retained") or \
                    d.get("prev_ambient_dbfs")
                cal["threshold_dbfs"] = d.get("threshold_dbfs")
                cal["margin_db"] = d.get("margin_db")
                cal["reason"] = d.get("reason")
                cal["attempts_used"] = d.get("attempts")
                cal["persisted"] = d.get("persisted")
                cal["speech_restored_mode"] = \
                    d.get("speech_restored_mode")
                cal["quality"] = {k: d.get(k) for k in
                                  ("samples", "observed_ms",
                                   "suppressed_ms", "peak_dbfs",
                                   "spread_db", "contaminated_ms")}
        elif t.startswith("interaction."):
            sess = d.get("session")
            sr = rec.isession
            if t == "interaction.armed":
                sr = {"session": sess, "armed_ms": elapsed,
                      "params": d.get("params") or {},
                      "threshold_dbfs": d.get("threshold_dbfs"),
                      "ambient_dbfs": d.get("ambient_dbfs"),
                      "exec_id": d.get("exec_id"),
                      "events": [], "outcome": None,
                      "category": None}
                rec.isession = sr
                rep["interaction"]["sessions"].append(sr)
            elif sr is not None:
                sr["events"].append({"elapsed_ms": elapsed,
                                     "type": t, "data": d})
                if t in ("interaction.classified",
                         "interaction.response_complete",
                         "interaction.unrecognized",
                         "interaction.timeout",
                         "interaction.cancelled",
                         "interaction.error"):
                    sr["outcome"] = t.split(".", 1)[1]
                    sr["ended_ms"] = elapsed
                    sr["category"] = d.get("category")
                    sr["detail"] = d
                elif t == "interaction.listening":
                    sr["listening_ms"] = elapsed
                    sr["armed_to_listening_ms"] = \
                        d.get("armed_to_listening_ms")
                elif t == "interaction.speech_started":
                    sr["speech_started_ms"] = elapsed
                elif t == "interaction.speech_ended":
                    sr["speech_ended_ms"] = elapsed
                    sr["speech_ms"] = d.get("speech_ms")
                    sr["peak_dbfs"] = d.get("peak_dbfs")
        elif t.startswith("speech."):
            if t == "speech.interaction.session_started":
                rep["speech"]["session"] = {
                    "session": d.get("session"),
                    "exec_id": d.get("exec_id"),
                    "started_ms": elapsed,
                    "restore_mode": d.get("from"),
                    "grammar": d.get("grammar"),
                    "spec": d.get("spec"),
                    "ended_ms": None, "restored_mode": None}
            elif t == "speech.interaction.session_ended":
                s = rep["speech"].get("session")
                if s is not None:
                    s["ended_ms"] = elapsed
                    s["restored_mode"] = d.get("restored_mode")
                    s["reason"] = d.get("reason")
            elif t in ("speech.interaction.matched",
                       "speech.interaction.unmatched"):
                rep["speech"]["attempts"].append({
                    "elapsed_ms": elapsed, "result": t.rsplit(".", 1)[1],
                    "text": d.get("text"), "normalized": d.get("normalized"),
                    "confidence": d.get("confidence"),
                    "category": d.get("category"),
                    "phrase": d.get("phrase"),
                    "score": d.get("score"),
                    "reason": d.get("reason"),
                    "candidates": d.get("candidates"),
                    "latency_ms": d.get("latency_ms"),
                    "session": d.get("session")})
            elif t in ("speech.recognition.final",
                       "speech.activation.matched",
                       "speech.activation.rejected"):
                rep["speech"]["attempts"].append({
                    "elapsed_ms": elapsed, "result": t,
                    "text": d.get("text"), "normalized": d.get("normalized"),
                    "confidence": d.get("confidence"),
                    "score": d.get("score"), "phrase": d.get("phrase"),
                    "rule_id": d.get("rule_id"),
                    "reason": d.get("reason"),
                    # experience sequencing evidence — candidates,
                    # selected member, selection reason, history and
                    # cooldown state at activation time (P1b)
                    "group": d.get("group"),
                    "experience_id": d.get("experience_id")})

    # -- close -------------------------------------------------------------
    _OUTCOMES = {
        "experience_completed": "completed",
        "experience_aborted": "aborted",
        "experience_faulted": "faulted",
        "playback_completed": "completed",
        "playback_stopped": "aborted",
        "playback_failed": "faulted",
        "audio_completed": "completed",
        "audio_failed": "faulted",
        "audio_stopped": "aborted",
        "interaction.classified": "completed",
        "interaction.response_complete": "completed",
        "interaction.unrecognized": "completed",
        "interaction.timeout": "timed_out",
        "interaction.cancelled": "aborted",
        "interaction.error": "faulted",
        "speech.activation.matched": "completed",
        "speech.activation.rejected": "completed",
    }

    def _mark_close(self, key, rec, entry, outcome=None, reason=None):
        """Event path (caller holds _lock): set terminal identity only —
        snapshots, validation and persistence move to _finalize_rec on
        the writer thread so no I/O or subsystem lock waits here."""
        rep = rec.rep
        ex = rep["execution"]
        t = entry.get("event_type") if entry else None
        if outcome is None:
            outcome = self._OUTCOMES.get(t, "completed")
        if reason is None and entry:
            d = entry.get("data") or {}
            reason = d.get("reason") or d.get("outcome_reason") or \
                (entry.get("message") or "")[:200]
        ex["outcome"] = outcome
        ex["termination_reason"] = reason
        ex["ended_at"] = (entry or {}).get("timestamp") or \
            datetime.now(timezone.utc).isoformat()
        end_mono = (entry or {}).get("t_mono") or time.monotonic()
        ex["elapsed_ms"] = int(round((end_mono - rec.t0_mono) * 1000))
        rep["_close_mono"] = end_mono
        rep["status"] = "completed"
        rec.closed_at = end_mono
        self._open.pop(key, None)
        if key in self._open_order:
            self._open_order.remove(key)
        self._closing.append((key, rec))
        self._wake.set()            # finalize promptly — subsystem
                                    # snapshots at close must capture THIS
                                    # execution's state, not a later one's
                                    # (R0096/R0097 av-snapshot leak)

    def _finalize_rec(self, key, rec):
        """Writer thread: final snapshots + validation + persist.

        Ordering matters: exec-owned subsystem snapshots are taken FIRST
        — before the heavy deferred init (environment probes can cost
        seconds) — so they still reflect THIS execution's tail state,
        not a successor's (R0096 av snapshot showed R0097's instance)."""
        rep = rec.rep
        close_snap = {}
        for prov in ("av", "audio"):
            close_snap[prov] = self._prov(prov)
        close_snap["final_state"] = self._prov(
            "final_state", rep["execution"].get("id"))
        if rec.needs_init:
            self._init_record(rec)
            rec.needs_init = False
        rep["provenance"]["generated_at"] = \
            datetime.now(timezone.utc).isoformat()
        rep["media"]["av"] = close_snap["av"]
        rep["audio"]["snapshot"] = close_snap["audio"]
        # exec-window queue maxima — measured over this execution's
        # window, distinct from the lifetime maxima in stats
        mstats = ((close_snap["audio"] or {}).get("mixer") or
                  {}).get("stats") or {}
        rep["audio"]["queue_max_ms_exec"] = mstats.get(
            "pipe_queue_max_ms_win")
        rep["audio"]["alsa_delay_max_ms_exec"] = mstats.get(
            "alsa_delay_max_ms_win")
        mend = self._prov("mixer_stats")
        if mend:
            rep["audio"]["mixer_stats_end"] = mend
            rep["audio"]["mixer_stats_end_elapsed_ms"] = round(
                (time.monotonic() - rec.t0_mono) * 1000)
            mstart = rep["audio"].get("mixer_stats_start") or {}
            rep["audio"]["mixer_stats_delta"] = {
                k: mend[k] - mstart.get(k, 0)
                for k in mend
                if isinstance(mend.get(k), (int, float))
                and isinstance(mstart.get(k), (int, float))}
        fs = close_snap["final_state"]
        fs_missing = not fs
        if fs:
            rep["final_state"] = fs
        else:
            # honest gap — an empty dict silently read as 'verified
            # clean'; mark the snapshot as unavailable instead
            rep["final_state"] = {
                "available": False,
                "findings": ["final_state snapshot unavailable — "
                             "post-termination state unverified"]}
        for srec in (rep.get("timeline") or {}).get("scenes") or []:
            if srec.get("outcome") == "open":
                # a scene still 'open' at close means its scene_completed
                # never landed before the terminal event — reconcile
                # honestly rather than misreading as a dropped transition
                srec["outcome"] = "open_at_termination"
        rep["provenance"]["finalized_at"] = \
            datetime.now(timezone.utc).isoformat()
        rep["resource_summary"] = resource_summary(
            rep.get("resource_samples"))
        rep["telemetry"]["events_total"] = \
            len(rep["events"]) + rep["telemetry"]["events_dropped"]
        rep["telemetry"]["samples"] = len(rep["resource_samples"])
        rep["warnings"] = derive_warnings(rep)
        if fs_missing:
            rep["warnings"].append(
                "final-state snapshot unavailable — post-termination "
                "state unverified")
        errs = validate_report(rep)
        if errs:
            rep["status"] = "incomplete"
            rep["warnings"] += [f"schema: {e}" for e in errs[:5]]
        with self._lock:
            self.finalized[key] = rep
            self.finalized = dict(
                list(self.finalized.items())[-64:])
            self._history.append(summary(rep))
            self._history = self._history[-500:]
        self._persist(rep)

    def _clean(self, rep):
        return {k: v for k, v in rep.items() if not k.startswith("_")}

    def _persist(self, rep):
        if self.store is None:
            return
        try:
            self.store.finalize(self._clean(rep))
        except Exception as e:
            rep["telemetry"]["persistence_errors"] += 1
            log.warning("report persist failed: %s", e)

    def _post_context(self):
        """Fold post-window context events into just-closed records —
        called by the writer loop (bounded look-back). A finalized
        record keeps collecting ambient events for context_s after its
        terminal event so the journal shows the settle/restore tail."""
        for rep in list(self.finalized.values()):
            close_mono = rep.get("_close_mono")
            if close_mono is None:
                continue
            if time.monotonic() - close_mono > \
                    float(self.cfg["context_s"]) * 2:
                continue                     # window long past
            last_seq = max((e.get("seq") or -1)
                           for e in rep["events"]) if rep["events"] \
                else -1
            t0_mono = close_mono - \
                (rep["execution"].get("elapsed_ms") or 0) / 1000.0
            added = 0
            for tm, ev in self._context_ring:
                if (ev.get("seq") or -1) <= last_seq:
                    continue
                if tm - close_mono > float(self.cfg["context_s"]):
                    break                    # ring is time-ordered
                cap = int(self.cfg["max_events_per_exec"])
                if len(rep["events"]) >= cap:
                    rep["telemetry"]["events_dropped"] += 1
                    continue
                je = journal_event(
                    ev, elapsed_ms=round((tm - t0_mono) * 1000),
                    scope="context")
                ev_eid = (ev.get("data") or {}).get("exec_id")
                rep_eid = rep["execution"].get("exec_id") or \
                    rep["execution"].get("id")
                if ev_eid and ev_eid != rep_eid:
                    # context row belongs to a different execution —
                    # journaled for situational truth but explicitly
                    # flagged so nobody reads it as this run's work
                    je["foreign_execution"] = ev_eid
                rep["events"].append(je)
                added += 1
                srec = rep.get("_rec")
                if srec is not None:
                    # structured reconciliation continues past close —
                    # e.g. speech.interaction.session_ended landing
                    # after the terminal event still fills ended_ms /
                    # restored_mode; a late scene_completed still
                    # closes the departure scene. STRICT exec-isolation:
                    # only events this execution owns may touch its
                    # structured fields — a later execution's context
                    # events journal as context only (R0093–R0096).
                    try:
                        if srec.owns(ev):
                            self._collect(srec, ev)
                    except Exception:
                        pass
            if added:
                rep["telemetry"]["events_total"] = \
                    len(rep["events"]) + \
                    rep["telemetry"]["events_dropped"]
                rep["warnings"] = derive_warnings(rep)
                for srec in (rep.get("timeline") or {}) \
                        .get("scenes") or []:
                    if srec.get("outcome") == "open":
                        srec["outcome"] = "open_at_termination"
                if self.store:
                    try:
                        self.store.update(self._clean(rep))
                    except Exception:
                        rep["telemetry"]["persistence_errors"] += 1
            # verified cleanup: a second subsystem snapshot after the
            # grace delay — final_state stays the at-termination truth;
            # final_state_verified shows what actually settled, and
            # cleanup flags findings that resolved vs persist (spec:
            # distinguish execution termination from verified cleanup)
            if rep.get("_verified") is not True and \
                    time.monotonic() - close_mono >= \
                    float(self.cfg["verify_delay_s"]):
                rep["_verified"] = True
                try:
                    vs = self._prov(
                        "final_state",
                        rep["execution"].get("id")) or {}
                except Exception:
                    vs = {}
                if vs:
                    rep["final_state_verified"] = vs
                    now_f = set((vs.get("findings")) or [])
                    was_f = set((rep.get("final_state") or {})
                                .get("findings") or [])
                    rep["cleanup"] = {
                        "resolved": sorted(was_f - now_f),
                        "persistent": sorted(now_f & was_f),
                        "new": sorted(now_f - was_f)}
                    if self.store:
                        try:
                            self.store.update(self._clean(rep))
                        except Exception:
                            rep["telemetry"]["persistence_errors"] += 1

    # -- maintenance threads --------------------------------------------
    def _writer_loop(self):
        while True:
            # wait for the flush cadence, a close needing prompt
            # finalize (_wake — exec-isolation for close-time
            # snapshots), or shutdown (_stop)
            self._wake.wait(float(self.cfg["flush_interval_s"]))
            self._wake.clear()
            if self._stop.is_set():
                return
            self._drain()

    def _drain(self):
        """All I/O + provider work for the recorder, serialized on the
        writer thread: deferred inits, closes, dirty flushes, stale
        sweeps, post-context tails."""
        try:
            with self._lock:
                init = [r for r in self._open.values() if r.needs_init]
                closing = list(self._closing)
                self._closing.clear()
            # closings first — a finalized record's close-time snapshots
            # must capture ITS execution's tail state before the slow
            # init probes run (exec-isolation, R0096→R0097)
            for key, rec in closing:
                try:
                    self._finalize_rec(key, rec)
                except Exception:
                    pass
            for rec in init:
                try:
                    self._init_record(rec)
                    rec.needs_init = False
                    rec.dirty = True
                except Exception:
                    pass
            self._flush_dirty()
            self._sweep_stale()
            self._post_context()
        except Exception:
            pass

    def _sampler_loop(self):
        while not self._stop.wait(float(self.cfg["sample_interval_s"])):
            try:
                self._sample_once()
            except Exception:
                pass

    def _sample_once(self):
        with self._lock:
            open_recs = list(self._open.values())
        if not open_recs:
            return
        cpu = diagnostics._cpu_percent()
        mem = diagnostics._mem_percent()
        temp = diagnostics._cpu_temp()
        for rec in open_recs:
            cap = 720
            if len(rec.rep["resource_samples"]) >= cap:
                continue
            rec.rep["resource_samples"].append({
                "elapsed_ms": round((time.monotonic() - rec.t0_mono)
                                    * 1000),
                "cpu_percent": cpu,
                "memory_percent": mem,
                "cpu_temp_c": temp,
            })
            rec.dirty = True

    def _flush_dirty(self):
        if self.store is None:
            return
        with self._lock:
            dirty = [r for r in self._open.values() if r.dirty]
        for rec in dirty:
            try:
                self.store.save_open(self._clean(rec.rep))
                rec.dirty = False
            except Exception:
                rec.rep["telemetry"]["persistence_errors"] += 1

    def _sweep_stale(self):
        now = time.monotonic()
        with self._lock:
            stale = [(k, r) for k, r in self._open.items()
                     if now - r.t0_mono > float(self.cfg["max_open_s"])]
            for key, rec in stale:
                self._mark_close(key, rec, None,
                                 outcome="interrupted",
                                 reason="no terminal event within "
                                 f"{self.cfg['max_open_s']}s — stale")

    # -- public surface ----------------------------------------------------
    def get(self, exec_id):
        with self._lock:
            for r in self._open.values():
                if r.rep["execution"]["id"] == exec_id:
                    return self._view(r.rep)
            for rep in self.finalized.values():
                if rep["execution"]["id"] == exec_id:
                    return self._view(rep)
        if self.store:
            rep = self.store.get(exec_id)
            if rep is not None:
                return self._view(rep)
        return None

    def _view(self, rep):
        """Apply transcript privacy on the way out — stored record keeps
        full evidence when configured; export/view honor the mode."""
        from shared.execution_report import redact_transcripts
        return redact_transcripts(self._clean(rep))

    def list(self, filters=None):
        f = filters or {}
        rows = list(self._history)
        if self.store:
            rows = self.store.list(filters)
            live = {r["id"] for r in rows}
            for r in self._history:
                if r["id"] not in live and summary_matches(r, f):
                    rows.append(r)
        else:
            rows = [r for r in rows if summary_matches(r, f)]
        with self._lock:
            live = {r["id"] for r in rows}
            for r in self._open.values():
                s = summary(r.rep)
                if s["id"] not in live and summary_matches(s, f):
                    rows.append(s)
        rows.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        lim = int(f.get("limit") or 200)
        return rows[:lim]

    def active(self):
        with self._lock:
            return [summary(r.rep) for r in self._open.values()]

    def annotate(self, exec_id, obs):
        with self._lock:
            for r in self._open.values():
                if r.rep["execution"]["id"] == exec_id:
                    r.rep.setdefault("observations", []).append(dict(obs))
                    rec = obs.get("recording_reference") or \
                        obs.get("recording_notes")
                    if rec:
                        r.rep.setdefault("recording", {})
                        if obs.get("recording_reference"):
                            r.rep["recording"]["reference"] = \
                                obs["recording_reference"]
                        if obs.get("recording_notes"):
                            r.rep["recording"]["notes"] = \
                                obs["recording_notes"]
                    r.dirty = True
                    return r.rep
            for rep in self.finalized.values():
                if rep["execution"]["id"] != exec_id:
                    continue
                rep.setdefault("observations", []).append(dict(obs))
                if self.store:
                    try:
                        self.store.update(self._clean(rep))
                    except Exception:
                        rep["telemetry"]["persistence_errors"] += 1
                return rep
        if self.store:
            return self.store.annotate(exec_id, obs)
        return None

    def delete(self, exec_id):
        removed = False
        with self._lock:
            for key, rep in list(self.finalized.items()):
                if rep["execution"]["id"] == exec_id:
                    del self.finalized[key]
                    removed = True
            before = len(self._history)
            self._history = [s for s in self._history
                             if s["id"] != exec_id]
            removed = removed or len(self._history) < before
        if self.store:
            removed = self.store.delete(exec_id) or removed
        return removed

    def close_all(self, reason="runtime shutdown"):
        with self._lock:
            for key, rec in list(self._open.items()):
                self._mark_close(key, rec, None,
                                 outcome="interrupted", reason=reason)

    def shutdown(self):
        self.close_all("runtime shutdown")
        self._drain()
        self._stop.set()
        self._wake.set()
        for t in (self._writer, self._sampler):
            if t:
                t.join(timeout=2)
        self._drain()
        self._flush_dirty()

    def status(self):
        with self._lock:
            return {"enabled": self._enabled,
                    "open": [r.rep["execution"]["id"]
                             for r in self._open.values()],
                    "finalized_cached": len(self.finalized),
                    "dropped_events": self._dropped_total,
                    "store_dir": str(self.store.dir) if self.store
                    else None}


# ------------------------------------------------------------- snapshots
def config_snapshot(ctx):
    """Effective configuration + provenance (defaults / YAML / persisted
    overrides / env) — secrets redacted. Spec §6."""
    cfg = ctx.config
    effective = dict(cfg.to_safe_dict())
    for extra in ("media", "lifecycle", "network", "reporting",
                  "max_upload_mb", "screenshot_enabled",
                  "state_timeouts"):
        effective[extra] = _redact(getattr(cfg, extra, None))
    yaml_raw = _redact(getattr(cfg, "_yaml_raw", {}) or {})
    env_used = list(getattr(cfg, "_env_used", []) or [])
    persisted = {}
    for name, path in (("audio", getattr(ctx, "_audio_file", None)),
                       ("interaction",
                        getattr(ctx, "_interaction_file", None)),
                       ("speech", getattr(ctx, "_speech_file", None)),
                       ("display", getattr(ctx, "_display_file", None))):
        if not path:
            continue
        try:
            persisted[name] = _redact(
                json.loads(Path(path).read_text()))
        except (OSError, ValueError):
            persisted[name] = None
    yaml_flat = _flatten(yaml_raw)
    # Runtime-applied truth — Studio runtime-apply can update engine
    # state without rewriting the config-file view; what the subsystem
    # actually used wins over cfg attrs (spec: effective config must
    # represent what the subsystem used during the execution).
    applied = {}
    try:
        eng = getattr(ctx, "audio", None)
        if eng is not None:
            applied["volume"] = eng.master.get("volume")
            me = getattr(eng, "_media_effective", None)
            if me:
                applied["media_effective_volume"] = me()
            avs = getattr(eng, "av_sync_ms", None)
            if avs is not None:
                applied["audio.av_sync_ms"] = avs
    except Exception:
        pass
    for name in ("interaction", "speech"):
        try:
            eng = getattr(ctx, name, None)
            st = eng.status() if eng is not None and \
                hasattr(eng, "status") else {}
            ec = (st or {}).get("config")
            if isinstance(ec, dict) and ec:
                applied[name] = dict(ec)
        except Exception:
            pass
    readback = None
    try:
        itx = getattr(ctx, "interaction", None)
        prov = (((itx.status() or {}).get("provider"))
                if itx is not None and hasattr(itx, "status")
                else {}) or {}
        readback = {k: prov.get(k) for k in
                    ("threshold_dbfs", "sensitivity", "ambient_dbfs",
                     "device", "margin_db", "source")
                    if prov.get(k) is not None} or None
    except Exception:
        pass
    # overlay applied values onto effective + record discrepancies
    eff_flat = _flatten(effective)
    app_flat = {k: v for k, v in applied.items()
                if not isinstance(v, dict)}
    for k, v in applied.items():
        if isinstance(v, dict):
            for sk, sv in _flatten(v).items():
                app_flat[f"{k}.{sk}"] = sv
    discrepancies = []
    for key, val in sorted(app_flat.items()):
        if eff_flat.get(key) == val:
            continue
        discrepancies.append({
            "key": key, "config_view": eff_flat.get(key),
            "applied": val, "source": "runtime_applied"})
        node, parts = effective, key.split(".")
        for p in parts[:-1]:
            nxt = node.get(p)
            if not isinstance(nxt, dict):
                nxt = {}
                node[p] = nxt
            node = nxt
        node[parts[-1]] = val
        eff_flat[key] = val
    pers_flat = {k: v for pf in persisted.values()
                 for k, v in _flatten(pf or {}).items()}
    app_keys = {d["key"] for d in discrepancies}
    overrides = []
    for key, eff in sorted(eff_flat.items()):
        yaml_v = yaml_flat.get(key)
        pers_v = pers_flat.get(key)
        if yaml_v is not None and pers_v is not None and \
                yaml_v != pers_v and eff == pers_v:
            overrides.append({
                "key": key, "yaml": yaml_v, "persisted": pers_v,
                "effective": eff, "source": "persisted"})
        elif yaml_v is not None and yaml_v != eff:
            overrides.append({
                "key": key, "yaml": yaml_v,
                "persisted": pers_v if pers_v is not None else None,
                "effective": eff,
                "source": ("runtime_applied" if key in app_keys else
                           "persisted" if pers_v == eff else
                           ("env" if key.split(".")[0] in env_used or
                            key in env_used else "derived"))})
        elif yaml_v is None and pers_v is not None and pers_v != eff:
            overrides.append({
                "key": key, "yaml": None, "persisted": pers_v,
                "effective": eff,
                "source": "runtime_applied" if key in app_keys
                          else "derived"})
    return {"effective": effective,
            "applied": applied or None,
            "interaction_readback": readback,
            "discrepancies": discrepancies,
            "sources": {"yaml": yaml_raw,
                        "yaml_path": str(getattr(
                            cfg, "_yaml_path", "")),
                        "env": env_used,
                        "persisted": persisted,
                        "defaults": "runtime.config.DEFAULTS"},
            "overrides": overrides}


def environment_snapshot(ctx, cache=None):
    """Hardware + operational environment — bounded probes, cacheable.
    Spec §7. cache: mutable dict for cross-execution reuse."""
    cache = cache if cache is not None else {}
    now = time.time()
    if cache.get("at") and now - cache["at"] < 120:
        return cache["snap"]
    from . import hw_ids
    cfg = ctx.config
    snap = {
        "host": diagnostics.collect(cfg.media_dir),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "display": diagnostics.probe_display(
            getattr(cfg, "display_env", None)),
        "display_config": _redact(getattr(cfg, "display", {})),
        "audio_devices": {
            "playback": hw_ids.playback_devices(),
            "capture": hw_ids.capture_devices(),
            "resolved_output": getattr(
                ctx, "audio_output_resolution", None)},
        "usb_devices": usb_devices(),
        "components": {
            "ffmpeg": _cmd_version(["ffmpeg", "-version"]),
            "vlc": _cmd_version(["vlc", "--version"]),
            "runtime": C.VERSION,
            "media_backend": getattr(
                getattr(ctx.media, "backend", None), "name", None),
            "audio_backend": getattr(
                getattr(ctx.audio, "backend", None), "name", None),
            "interaction_provider": getattr(
                getattr(ctx.interaction, "provider", None),
                "name", None),
            "speech_provider": getattr(
                getattr(getattr(ctx, "speech", None), "provider", None),
                "name", None),
        },
        "network": _net_status(ctx),
        "lifecycle": ctx.lifecycle.status() if getattr(
            ctx, "lifecycle", None) else None,
        "readiness": ctx.readiness_report() if getattr(
            ctx, "readiness", None) else None,
        "health_overview": ctx.health.overview() if getattr(
            ctx, "health", None) else None,
        "probed_at": datetime.now(timezone.utc).isoformat(),
    }
    cache["at"], cache["snap"] = now, snap
    return snap


def _net_status(ctx):
    net = getattr(ctx, "network", None)
    if net is None:
        return None
    try:
        st = getattr(net, "status", None)
        return st() if st else None
    except Exception:
        return None


def final_state(ctx, exec_id=None):
    """Final subsystem states + unexpected retained resources.
    Spec §15."""
    fs = {"runtime_state": ctx.sm.state if getattr(ctx, "sm", None)
          else None,
          "maintenance": getattr(ctx, "maintenance", None),
          "clock": clock_probe(),
          "director": None, "media": None, "audio": None,
          "interaction": None, "speech": None, "esp32": None,
          "findings": []}
    try:
        fs["director"] = ctx.director.snapshot()
    except Exception:
        pass
    try:
        fs["media"] = ctx.media.playback_status()
    except Exception:
        pass
    try:
        fs["audio"] = ctx.audio.snapshot()
    except Exception:
        pass
    try:
        fs["interaction"] = ctx.interaction.status()
    except Exception:
        pass
    try:
        fs["speech"] = ctx.speech.status() if getattr(
            ctx, "speech", None) else None
    except Exception:
        pass
    try:
        fs["esp32"] = ctx.esp32.status() if getattr(
            ctx, "esp32", None) else None
    except Exception:
        pass
    # --- findings: retained resources vs expected quiescence ----------
    try:
        insts = (fs["audio"] or {}).get("instances") or []
        leaked = [i for i in insts
                  if not exec_id or i.get("exec_id") in (None, exec_id)]
        if leaked:
            fs["findings"].append(
                f"{len(leaked)} audio instance(s) still active: "
                + ", ".join(str(i.get("id")) for i in leaked[:5]))
    except Exception:
        pass
    try:
        istate = (fs["interaction"] or {}).get("state")
        if istate in ("armed", "listening", "speech_active",
                      "end_of_speech_candidate"):
            fs["findings"].append(
                f"interaction session still active ({istate})")
    except Exception:
        pass
    try:
        smode = (fs["speech"] or {}).get("mode")
        if smode == "interaction":
            fs["findings"].append(
                "speech recognition still in interaction mode — "
                "global activation not restored")
    except Exception:
        pass
    try:
        pstatus = (fs["media"] or {}).get("status")
        if pstatus in (C.PB_STARTING, C.PB_ACTIVE, C.PB_PAUSED):
            fs["findings"].append(
                f"media playback still active ({pstatus})")
    except Exception:
        pass
    try:
        dstate = (fs["director"] or {}).get("state")
        if dstate == "running":
            fs["findings"].append("director still running")
    except Exception:
        pass
    return fs


def asset_manifest(ctx, definition):
    """Asset manifest for a definition — ids resolved against the
    on-device index; availability is honest (missing is reported)."""
    out = []
    seen = set()
    def _add(ref):
        aid = None
        if isinstance(ref, dict):
            aid = ref.get("asset_id")
        elif isinstance(ref, str):
            aid = ref
        if not aid or aid in seen:
            return
        seen.add(aid)
        entry = None
        try:
            entry = ctx.assets.get(aid)
        except Exception:
            entry = None
        meta = (entry or {}).get("meta") or {}
        out.append({
            "asset_id": aid,
            "available": bool(entry and ctx.assets.path_for(aid)),
            "filename": (entry or {}).get("filename") or
                        meta.get("filename"),
            # exact content identity — pins which revision a cue played
            # (P2 asset integrity; stale deployed revisions are
            # provable from the report)
            "checksum_sha256": (entry or {}).get("checksum_sha256") or
                               meta.get("checksum_sha256"),
            "revision": meta.get("version") or meta.get("revision"),
            "name": meta.get("name"),
            "type": meta.get("media_type") or meta.get("asset_type"),
            "duration_s": meta.get("duration_sec") or
                          meta.get("duration_s"),
            "resolution": meta.get("resolution") or meta.get("dims"),
            "category": meta.get("category")})
    for scene in (definition or {}).get("scenes") or []:
        for cue in scene.get("cues") or []:
            p = cue.get("params") or {}
            _add(p.get("asset_id"))
            if p.get("path"):
                out.append({"asset_id": None, "available": None,
                            "filename": p["path"], "name": p["path"],
                            "type": "path", "duration_s": None,
                            "checksum_sha256": None, "revision": None,
                            "resolution": None,
                            "category": None})
        for ref in (scene.get("assets") or []):
            _add(ref)
    groups = (((definition or {}).get("experience") or {})
              .get("audio_groups") or {})
    for members in groups.values():
        for m in members or []:
            _add(m)
    return out
