"""Execution Run Report — canonical record model (schema v1.0).

One JSON record per execution is the authoritative engineering artifact.
Runtime builds it live (runtime/reporting.py); Studio renders it; the
CSV/PDF exports derive from it. This module is pure-python and I/O-free —
it defines the schema, validates records, and renders derived views.

Rules (mirrors the diagnostics contract):
  * unmeasurable values are null with explicit supported:false markers —
    never fabricated
  * scope/context distinctions are explicit, never implied
  * transcripts follow the record's privacy.transcript_mode
"""

import csv
import hashlib
import io
import json

EXECUTION_REPORT_SCHEMA_VERSION = "1.0"

EXECUTION_TYPES = [
    "directed_experience",   # Experience Director run
    "manual_playback",       # operator video/media playback
    "audio_playback",        # standalone audio play/test
    "voice_activation",      # voice-activation match/reject attempt
    "interaction_test",      # guest-interaction session outside an exec
    "rehearsal",             # simulated rehearsal (Studio-side)
]

# 'in_progress'/'incomplete'/'interrupted' are statuses; outcome is the
# final verdict of a finished execution.
EXECUTION_OUTCOMES = [
    "completed", "aborted", "faulted", "timed_out", "interrupted",
]

REPORT_STATUSES = [
    "in_progress",   # still capturing
    "completed",     # finalized normally (any outcome)
    "incomplete",    # finalized with missing evidence
    "interrupted",   # runtime died mid-execution; recovered partial
    "recovered",     # older partial recovered post-hoc
]

ACCEPTANCE_STATUSES = [
    "not_reviewed", "passed", "failed", "conditional",
]

TRIGGER_KINDS = [
    "api", "auto", "presence", "voice_activation", "manual",
    "event", "cue", "maintenance", "unknown",
]

TRANSCRIPT_MODES = ["full", "redacted", "none"]

_TERMINAL_EVENTS = {
    "experience_completed", "experience_aborted", "experience_faulted",
    "playback_completed", "playback_stopped", "playback_failed",
    "audio_completed", "audio_failed", "audio_stopped",
    "interaction.classified", "interaction.response_complete",
    "interaction.unrecognized", "interaction.timeout",
    "interaction.cancelled", "interaction.error",
}


# ------------------------------------------------------------------ helpers
def definition_hash(definition):
    """Stable identity of a deployed definition — sha256 over canonical
    JSON, truncated for readability. The report also embeds the full
    definition; the hash is the cheap comparison key between runs."""
    blob = json.dumps(definition or {}, sort_keys=True,
                      separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


def new_run_id(seq):
    return f"R{int(seq):04d}"


def blank_report(exec_id, run_id, exec_type):
    """Skeleton every record starts from — fields always present so
    consumers never branch on missing keys."""
    return {
        "schema_version": EXECUTION_REPORT_SCHEMA_VERSION,
        "execution": {
            "id": exec_id,
            "run_id": run_id,
            "type": exec_type,
            "simulated": False,
            "trigger": {"kind": "unknown", "source": None},
            "experience": None,
            "definition_hash": None,
            "character_id": None,
            "device_id": None,
            "outcome": None,
            "termination_reason": None,
            "started_at": None,
            "ended_at": None,
            "elapsed_ms": None,
            "runtime_uptime_s": None,
        },
        "provenance": {
            "runtime": {"name": None, "version": None,
                        "git_commit": None, "git_dirty": None},
            "studio": {"name": None, "version": None,
                       "git_commit": None, "git_dirty": None},
            "generated_at": None,
        },
        "status": "in_progress",
        "configuration": {"effective": {}, "sources": {},
                          "overrides": []},
        "environment": {},
        "definition": None,
        "assets": [],
        "timeline": {"scenes": [], "cues": []},
        "decisions": [],
        "media": {"events": [], "av": None},
        "audio": {"events": [], "snapshot": None},
        "interaction": {"sessions": []},
        # ambient calibration performed inside this execution — null
        # when none ran; populated from interaction.calibration_*
        "calibration": None,
        "speech": {"attempts": [], "session": None},
        "events": [],
        "resource_samples": [],
        "resource_summary": {},
        "warnings": [],
        "final_state": {},
        "observations": [],
        "recording": {"reference": None, "notes": None},
        "privacy": {"transcript_mode": "full", "raw_audio": False},
        "telemetry": {"events_total": 0, "events_dropped": 0,
                      "journal_cap": 0, "context_truncated": False,
                      "persistence_errors": 0, "samples": 0},
    }


# ------------------------------------------------------------------ sections
def journal_event(entry, elapsed_ms=None, scope="context"):
    """One unified-journal row (schema §14)."""
    d = entry.get("data") or {}
    return {
        "seq": entry.get("seq"),
        "ts": entry.get("timestamp"),
        "elapsed_ms": elapsed_ms,
        "source": entry.get("source"),
        "type": entry.get("event_type"),
        "severity": entry.get("severity", "info"),
        "scope": scope,
        "exec_id": d.get("exec_id"),
        "scene_id": d.get("scene_id"),
        "correlation_id": entry.get("correlation_id"),
        "message": entry.get("message", ""),
        "data": d,
    }


def summary(rep):
    """Compact listing row for history/search."""
    ex = rep.get("execution") or {}
    exp = ex.get("experience") or {}
    return {
        "id": ex.get("id"),
        "run_id": ex.get("run_id"),
        "type": ex.get("type"),
        "simulated": ex.get("simulated", False),
        "device_id": ex.get("device_id"),
        "experience_id": exp.get("id"),
        "experience_name": exp.get("name"),
        "version": exp.get("version"),
        "outcome": ex.get("outcome"),
        "status": rep.get("status"),
        "started_at": ex.get("started_at"),
        "ended_at": ex.get("ended_at"),
        "elapsed_ms": ex.get("elapsed_ms"),
        "warnings": len(rep.get("warnings") or []),
        "events": (rep.get("telemetry") or {}).get("events_total", 0),
        "acceptance": _latest_acceptance(rep),
    }


def _latest_acceptance(rep):
    obs = rep.get("observations") or []
    for o in reversed(obs):
        if o.get("acceptance"):
            return o["acceptance"]
    return "not_reviewed"


def derive_warnings(rep):
    """Cross-check the final record for anomalies — pure function of the
    captured evidence, so recovered/partial records warn honestly."""
    w = list(rep.get("warnings") or [])
    ex = rep.get("execution") or {}
    tel = rep.get("telemetry") or {}
    fs = rep.get("final_state") or {}
    if tel.get("events_dropped"):
        w.append(f"{tel['events_dropped']} events dropped "
                 "(journal cap reached)")
    if tel.get("persistence_errors"):
        w.append(f"{tel['persistence_errors']} persistence failure(s)")
    if tel.get("context_truncated"):
        w.append("pre/post context window truncated by ring capacity")
    for f in fs.get("findings") or []:
        w.append(f"final-state: {f}")
    if ex.get("type") == "directed_experience" and \
            not (rep.get("timeline") or {}).get("scenes"):
        w.append("no scene telemetry captured")
    mism = [e for e in rep.get("events") or []
            if e.get("type") == "media.identity_mismatch"]
    if mism:
        d = mism[-1].get("data") or {}
        w.append(
            f"requested-vs-observed media identity mismatch "
            f"x{len(mism)} (expected item {d.get('expected_item')}, "
            f"observed {d.get('observed_item')})")
    return sorted(set(w))


def resource_summary(samples):
    """min/max/avg over the bounded samples — per metric, skipping
    unsupported (None) readings."""
    out = {}
    keys = ("cpu_percent", "memory_percent", "cpu_temp_c")
    for k in keys:
        vals = [s[k] for s in samples or []
                if isinstance(s.get(k), (int, float))]
        if vals:
            out[k] = {"min": round(min(vals), 1),
                      "max": round(max(vals), 1),
                      "avg": round(sum(vals) / len(vals), 1),
                      "n": len(vals)}
        else:
            out[k] = {"supported": False}
    return out


# ------------------------------------------------------------------ CSV
_CSV_FIELDS = ["seq", "ts", "elapsed_ms", "source", "type", "severity",
               "scope", "exec_id", "scene_id", "correlation_id",
               "message", "data_json"]


def events_csv(rep):
    """Chronological journal as CSV — schema-stable columns."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=_CSV_FIELDS)
    w.writeheader()
    for ev in rep.get("events") or []:
        row = {k: ev.get(k) for k in _CSV_FIELDS if k != "data_json"}
        row["data_json"] = json.dumps(ev.get("data") or {},
                                      separators=(",", ":"),
                                      default=str)
        w.writerow(row)
    return buf.getvalue()


# ------------------------------------------------------------------ validation
def validate_report(rep):
    """Schema sanity — returns list of error strings ([] = valid).
    Deliberately structural, not exhaustive: the record is allowed to
    carry extra keys; required keys and enum values are checked."""
    errors = []
    if not isinstance(rep, dict):
        return ["report is not an object"]
    if rep.get("schema_version") != EXECUTION_REPORT_SCHEMA_VERSION:
        errors.append(
            f"schema_version '{rep.get('schema_version')}' != "
            f"'{EXECUTION_REPORT_SCHEMA_VERSION}'")
    ex = rep.get("execution")
    if not isinstance(ex, dict):
        errors.append("missing 'execution' block")
    else:
        for f in ("id", "run_id", "type", "outcome", "started_at",
                  "simulated"):
            if f not in ex:
                errors.append(f"execution missing '{f}'")
        if ex.get("type") not in EXECUTION_TYPES:
            errors.append(f"execution.type '{ex.get('type')}' unknown")
        if ex.get("outcome") is not None and \
                ex["outcome"] not in EXECUTION_OUTCOMES:
            errors.append(f"execution.outcome "
                          f"'{ex.get('outcome')}' unknown")
    if rep.get("status") not in REPORT_STATUSES:
        errors.append(f"status '{rep.get('status')}' unknown")
    for i, ev in enumerate(rep.get("events") or []):
        if not isinstance(ev, dict) or "type" not in ev or \
                "ts" not in ev:
            errors.append(f"events[{i}] missing type/ts")
            break
    obs = rep.get("observations") or []
    for o in obs:
        acc = o.get("acceptance")
        if acc and acc not in ACCEPTANCE_STATUSES:
            errors.append(f"observation acceptance '{acc}' invalid")
    return errors


# ------------------------------------------------------------------ analysis
def milestones(rep):
    """Correlation anchors for external video: the highest-signal
    moments of the run in elapsed_ms order."""
    out = []
    for ev in rep.get("events") or []:
        t = ev.get("type")
        label = {
            "experience_started": "experience started",
            "experience_completed": "experience completed",
            "experience_aborted": "experience aborted",
            "experience_faulted": "experience faulted",
            "scene_entered": "scene entered",
            "scene_completed": "scene completed",
            "playback_started": "playback started",
            "media.first_frame": "first frame mapped",
            "playback_completed": "playback completed",
            "interaction.armed": "interaction armed",
            "interaction.listening": "listening window open",
            "interaction.speech_started": "guest speech detected",
            "interaction.classified": "response classified",
            "interaction.unrecognized": "response unrecognized",
            "interaction.timeout": "response window expired",
            "interaction.calibration_completed":
                "ambient calibration completed",
            "interaction.calibration_failed":
                "ambient calibration failed",
            "speech.interaction.matched": "category matched",
        }.get(t)
        if label:
            det = ""
            d = ev.get("data") or {}
            if t == "scene_entered":
                det = d.get("scene_id") or ""
            elif t == "interaction.classified":
                det = f"category={d.get('category')}"
            out.append({"elapsed_ms": ev.get("elapsed_ms"),
                        "ts": ev.get("ts"), "type": t,
                        "label": label, "detail": det})
    return out


def redact_transcripts(rep):
    """Return a copy honoring privacy.transcript_mode — 'redacted'
    replaces text with a length marker; 'none' strips transcript fields
    entirely. Categories/confidence/timings are kept either way: the
    classification evidence is not the private part."""
    mode = (rep.get("privacy") or {}).get("transcript_mode", "full")
    if mode == "full":
        return rep
    import copy
    rep = copy.deepcopy(rep)
    for ev in rep.get("events") or []:
        d = ev.get("data") or {}
        for key in ("text", "normalized"):
            if key in d and isinstance(d[key], str) and d[key]:
                d[key] = (f"<{len(d[key])} chars>"
                          if mode == "redacted" else None)
        ev["data"] = d
    for att in (rep.get("speech") or {}).get("attempts") or []:
        for key in ("text", "normalized"):
            if key in att and isinstance(att[key], str) and att[key]:
                att[key] = (f"<{len(att[key])} chars>"
                            if mode == "redacted" else None)
    return rep
