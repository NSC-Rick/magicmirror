"""Experience sequencing for voice-activation groups (P1b).

A group-bearing activation rule names an ordered or controlled-random
sequence of encounters ("Nice List Check" -> "Santa's Workshop" -> ...).
This module owns the SELECTION state: which encounter runs next,
successful-completion history, cooldown windows, the optional theatrical
'unavailable' experience, and failure semantics.

Pure state machine — no I/O, no threads; the SpeechEngine drives it and
persists its snapshot inside .speech.json so restart behavior is
explicit. A failed/aborted activation never silently consumes a
successful encounter: the pending member is only recorded to history on
'completed' (or after it has failed `max_failures` consecutive times,
recorded honestly as 'failed' so the sequence can still proceed).
"""

import random
import time

GROUP_MODES = ("ordered", "random")

GROUP_DEFAULTS = {
    "id": None,
    "members": [],
    "mode": "ordered",
    "wrap": False,                  # ordered + exhausted -> wrap to
                                    # first member, else 'unavailable'
    "cooldown_s": 0,                # group-level cooldown after a
                                    # completed encounter
    "unavailable_experience_id": None,   # theatrical "Santa is away"
    "unavailable_cooldown_s": 120,  # re-trigger guard for the
                                    # theatrical experience itself
    "max_failures": 2,              # consecutive failures before the
                                    # pending member is marked failed
                                    # and the sequence proceeds
}


def validate_group(group, rid="rule"):
    """Normalize one rule's group spec. Returns (clean, [errors])."""
    errors = []
    if group is None:
        return None, errors
    if not isinstance(group, dict):
        return None, [f"rule '{rid}': group must be an object"]
    g = dict(GROUP_DEFAULTS)
    gid = str(group.get("id") or "").strip()
    if not gid:
        errors.append(f"rule '{rid}': group.id required")
    g["id"] = gid or None
    members = [str(m).strip() for m in (group.get("members") or [])
               if str(m).strip()]
    if not members:
        errors.append(f"rule '{rid}': group.members must list "
                      "experience ids")
    g["members"] = members
    mode = group.get("mode", "ordered")
    if mode not in GROUP_MODES:
        errors.append(f"rule '{rid}': group.mode must be one of "
                      f"{GROUP_MODES}, got {mode!r}")
        mode = "ordered"
    g["mode"] = mode
    g["wrap"] = bool(group.get("wrap", False))
    try:
        g["cooldown_s"] = max(0, int(group.get("cooldown_s", 0)))
    except (TypeError, ValueError):
        errors.append(f"rule '{rid}': group.cooldown_s must be "
                      "numeric")
        g["cooldown_s"] = 0
    u = group.get("unavailable_experience_id")
    g["unavailable_experience_id"] = str(u) if u else None
    for k, lo, hi in (("unavailable_cooldown_s", 0, 86400),
                      ("max_failures", 1, 10)):
        try:
            g[k] = max(lo, min(hi, int(group.get(k, g[k]))))
        except (TypeError, ValueError):
            errors.append(f"rule '{rid}': group.{k} must be numeric")
    return g, errors


class ExperienceSequencer:
    """Per-group selection state — history, cooldowns, pending exec."""

    def __init__(self, now=None, rng=None):
        self._now = now or time.time
        self._rng = rng or random.Random()
        self._groups = {}           # gid -> runtime state dict

    # -- internal ------------------------------------------------------------
    def _g(self, gid):
        return self._groups.setdefault(gid, {
            "history": [],          # [{exp_id, exec_id, at, outcome}]
            "pending": None,        # {exp_id, exec_id, theatrical, at}
            "fail_counts": {},      # exp_id -> consecutive failures —
                                    # a member that keeps failing is
                                    # recorded 'failed' at max_failures
            "cooldown_until": 0.0,
            "unavailable_until": 0.0})

    # -- selection -------------------------------------------------------------
    def select(self, group):
        """Resolve the next experience for a group spec.

        Returns {"selected": exp_id|None, "reason": str,
                 "candidates": [...], "theatrical": bool,
                 "unavailable_id": ...}."""
        gid = group["id"]
        members = list(group.get("members") or [])
        st = self._g(gid)
        st["max_failures"] = group.get("max_failures") or 2
        now = self._now()
        done = [h["exp_id"] for h in st["history"]
                if h.get("outcome") != "pending"]
        base = {"group_id": gid, "history": done,
                "mode": group.get("mode", "ordered"),
                "cooldown_remaining_s": round(
                    max(0.0, st["cooldown_until"] - now), 1)}
        if st["pending"] is not None:
            # an activation is already in flight — no overlapping
            # launches may consume the sequence
            return {**base, "selected": None,
                    "reason": "in_flight",
                    "pending": st["pending"]["exp_id"]}
        if now < st["cooldown_until"]:
            return self._unavailable_or_reject(
                group, st, now, base, "cooldown")
        if not members:
            return {**base, "selected": None, "reason": "no_members"}
        if group.get("mode") == "random":
            # controlled random: never the most recent member
            pool = [m for m in members
                    if not done or m != done[-1]] or members
            return {**base, "selected": self._rng.choice(pool),
                    "reason": "random_pick", "candidates": pool}
        # ordered — next unplayed member in sequence
        played = set(done)
        nxt = next((m for m in members if m not in played), None)
        if nxt is None:
            if group.get("wrap"):
                nxt = members[0]
                return {**base, "selected": nxt,
                        "reason": "wrap", "candidates": members}
            return self._unavailable_or_reject(
                group, st, now, base, "sequence_complete")
        remaining = [m for m in members if m not in played]
        return {**base, "selected": nxt,
                "reason": "next_in_sequence", "candidates": remaining}

    def _unavailable_or_reject(self, group, st, now, base, reason):
        uid = group.get("unavailable_experience_id")
        if uid and now >= st["unavailable_until"]:
            return {**base, "selected": uid, "reason": reason,
                    "theatrical": True, "unavailable_id": uid}
        return {**base, "selected": None, "reason": reason,
                "theatrical_guarded": bool(uid),
                "unavailable_cooldown_remaining_s": round(
                    max(0.0, st["unavailable_until"] - now), 1)
                if uid else None}

    # -- lifecycle feedback -------------------------------------------------------
    def note_activated(self, gid, exp_id, exec_id, theatrical=False):
        st = self._g(gid)
        st["pending"] = {"exp_id": exp_id, "exec_id": exec_id,
                         "theatrical": bool(theatrical),
                         "at": self._now()}

    def note_terminal(self, exec_id, outcome):
        """Terminal observation for a pending activation —
        completed|aborted|faulted. Only 'completed' consumes the
        encounter; a member that keeps failing is recorded as 'failed'
        after max_failures so the sequence can proceed."""
        for gid, st in self._groups.items():
            p = st["pending"]
            if not p or p.get("exec_id") != exec_id:
                continue
            if p["theatrical"]:
                st["pending"] = None
                return {"gid": gid, "exp_id": p["exp_id"],
                        "recorded": "theatrical"}
            if outcome == "completed":
                st["history"].append({
                    "exp_id": p["exp_id"], "exec_id": exec_id,
                    "at": self._now(), "outcome": "completed"})
                st["fail_counts"].pop(p["exp_id"], None)
                st["pending"] = None
                return {"gid": gid, "exp_id": p["exp_id"],
                        "recorded": "completed"}
            fc = st["fail_counts"]
            fc[p["exp_id"]] = fc.get(p["exp_id"], 0) + 1
            if fc[p["exp_id"]] >= (st.get("max_failures") or 2):
                st["history"].append({
                    "exp_id": p["exp_id"], "exec_id": exec_id,
                    "at": self._now(), "outcome": "failed",
                    "failures": fc[p["exp_id"]]})
                del fc[p["exp_id"]]
                st["pending"] = None
                return {"gid": gid, "exp_id": p["exp_id"],
                        "recorded": "failed",
                        "failures": fc.get(p["exp_id"])}
            st["pending"] = None    # failed/aborted — same member
            return {"gid": gid, "exp_id": p["exp_id"],
                    "recorded": None}   # stays next; nothing consumed
        return None

    # -- cooldown bookkeeping -----------------------------------------------------
    def mark_completed(self, gid, cooldown_s):
        """Group cooldown after a completed (non-theatrical) encounter."""
        if cooldown_s:
            self._g(gid)["cooldown_until"] = self._now() + cooldown_s

    def mark_unavailable_shown(self, gid, cooldown_s):
        self._g(gid)["unavailable_until"] = self._now() + \
            max(0.0, float(cooldown_s or 0))

    # -- operator reset -------------------------------------------------------------
    def reset(self, gid=None):
        if gid is None:
            self._groups.clear()
        else:
            self._groups.pop(gid, None)

    # -- persistence -----------------------------------------------------------------
    def snapshot(self):
        return {gid: {"history": list(st["history"]),
                      "fail_counts": dict(st["fail_counts"]),
                      "cooldown_until": st["cooldown_until"],
                      "unavailable_until": st["unavailable_until"]}
                for gid, st in self._groups.items()}

    def status(self, now=None):
        now = (now or self._now)()
        return {gid: {
            "history": [h["exp_id"] for h in st["history"]],
            "history_detail": list(st["history"]),
            "pending": st["pending"],
            "cooldown_remaining_s": round(
                max(0.0, st["cooldown_until"] - now), 1),
            "unavailable_cooldown_remaining_s": round(
                max(0.0, st["unavailable_until"] - now), 1)}
            for gid, st in self._groups.items()}

    def restore(self, snap):
        for gid, st in (snap or {}).items():
            g = self._g(gid)
            g["history"] = list(st.get("history") or [])
            g["fail_counts"] = dict(st.get("fail_counts") or {})
            g["cooldown_until"] = float(
                st.get("cooldown_until") or 0.0)
            g["unavailable_until"] = float(
                st.get("unavailable_until") or 0.0)
