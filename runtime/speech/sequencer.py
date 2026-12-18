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


# -- standalone summoning sequences ---------------------------------------------
#
# A sequence is a first-class configuration entity (Studio-managed,
# persisted inside .speech.json) REFERENCED by activation rules via
# rule.sequence_id — unlike the legacy inline `group` spec. At activation
# time the engine synthesizes the group dict below and hands it to the
# same ExperienceSequencer, so selection/history/cooldown semantics are
# identical and legacy group-bearing rules keep working unchanged.

SEQUENCE_MODES = ("ordered",)       # selection strategies — MVP ordered
                                    # only; the field is declared now so
                                    # future strategies need no migration

SEQUENCE_DEFAULTS = {
    "id": None,
    "name": None,
    "description": "",
    "enabled": True,
    "selection": "ordered",
    "members": [],                  # ordered experience ids
    "terminal_experience_id": None, # optional final encounter (e.g. Pip)
    "inter_summon_cooldown_s": 20,  # min wait after ANY completed member
    "end_of_sequence_cooldown_s": 1800,  # wait after the final member;
                                    # on expiry progression resets to
                                    # the first member — no auto-play
    "max_failures": 2,              # consecutive failures before the
                                    # pending member is honestly
                                    # recorded 'failed' and skipped
    "revision": 1,                  # bumped on each spec change
}

_SEQUENCE_BOUNDS = {
    "inter_summon_cooldown_s": (0, 86400),
    "end_of_sequence_cooldown_s": (0, 86400 * 7),
    "max_failures": (1, 10),
    "revision": (1, 1 << 30),
}


def validate_sequence(spec):
    """Normalize one sequence dict. Returns (clean, [errors])."""
    errors = []
    spec = dict(spec or {})
    clean = dict(SEQUENCE_DEFAULTS)
    sid = str(spec.get("id") or "").strip()
    if not sid:
        errors.append("sequence.id required")
        sid = "sequence"
    clean["id"] = sid
    clean["name"] = str(spec.get("name") or sid)
    clean["description"] = str(spec.get("description") or "")
    clean["enabled"] = bool(spec.get("enabled", True))
    sel = spec.get("selection", "ordered")
    if sel not in SEQUENCE_MODES:
        errors.append(f"sequence '{sid}': selection must be one of "
                      f"{SEQUENCE_MODES}, got {sel!r}")
        sel = "ordered"
    clean["selection"] = sel
    members = [str(m).strip() for m in (spec.get("members") or [])
               if str(m).strip()]
    if not members:
        errors.append(f"sequence '{sid}': members must list "
                      "experience ids")
    clean["members"] = members
    t = spec.get("terminal_experience_id")
    t = str(t).strip() if t else None
    if t and t in members:
        errors.append(f"sequence '{sid}': terminal experience "
                      "must not also be a member")
        t = None
    clean["terminal_experience_id"] = t
    for k, (lo, hi) in _SEQUENCE_BOUNDS.items():
        try:
            clean[k] = max(lo, min(hi, int(
                spec.get(k, SEQUENCE_DEFAULTS[k]))))
        except (TypeError, ValueError):
            errors.append(f"sequence '{sid}': {k} must be numeric")
            clean[k] = SEQUENCE_DEFAULTS[k]
    return clean, errors


def validate_sequences(seqs):
    """Validate a sequence list — dedup ids (first wins).
    Returns (clean_map, [errors])."""
    clean, errors, seen = {}, [], set()
    for s in seqs or []:
        c, errs = validate_sequence(s)
        errors.extend(errs)
        if c["id"] in seen:
            errors.append(f"sequence '{c['id']}': duplicate id")
            continue
        seen.add(c["id"])
        if not errs:
            clean[c["id"]] = c
        else:
            # keep the invalid spec OUT — an invalid sequence never arms
            continue
    return clean, errors


def sequence_effective_members(spec):
    """Ordered member list including the optional terminal experience."""
    members = list((spec or {}).get("members") or [])
    t = (spec or {}).get("terminal_experience_id")
    if t:
        members.append(t)
    return members


def sequence_to_group(spec):
    """Translate a sequence entity into the legacy group spec shape the
    ExperienceSequencer consumes — selection machinery is shared."""
    return {
        "id": spec["id"],
        "members": sequence_effective_members(spec),
        "mode": "ordered",
        "wrap": False,               # end-of-sequence handled by the
                                     # eos cooldown, not silent wrap
        "cooldown_s": spec.get("inter_summon_cooldown_s", 0),
        "eos_cooldown_s": spec.get("end_of_sequence_cooldown_s", 0),
        "unavailable_experience_id": None,
        "unavailable_cooldown_s": 0,
        "max_failures": spec.get("max_failures", 2),
        "revision": spec.get("revision", 1),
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
            "unavailable_until": 0.0,
            "eos_until": 0.0,       # end-of-sequence cooldown —
                                    # completing the final member opens
                                    # it; expiry resets progression to
                                    # the first member (lazy, at select)
            "spec": None,           # last-seen {members, eos_cooldown_s}
                                    # — needed to detect final-member
                                    # completion in note_terminal
            "revision": None})      # spec revision at last select()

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
        st["spec"] = {"members": members,
                      "eos_cooldown_s": group.get("eos_cooldown_s")}
        st["revision"] = group.get("revision")
        now = self._now()
        done = [h["exp_id"] for h in st["history"]
                if h.get("outcome") != "pending"]
        base = {"group_id": gid, "history": done,
                "mode": group.get("mode", "ordered"),
                "cooldown_remaining_s": round(
                    max(0.0, st["cooldown_until"] - now), 1),
                "eos_remaining_s": round(
                    max(0.0, st["eos_until"] - now), 1)}
        if st["pending"] is not None:
            # an activation is already in flight — no overlapping
            # launches may consume the sequence
            return {**base, "selected": None,
                    "reason": "in_flight",
                    "pending": st["pending"]["exp_id"]}
        if st["eos_until"]:
            if now < st["eos_until"]:
                # end-of-sequence cooldown — the full arc completed and
                # the sequence is dormant until this window expires
                return self._unavailable_or_reject(
                    group, st, now, base, "end_of_sequence_cooldown")
            # expired — progression resets to the first member
            # deterministically; nothing auto-plays on expiry
            st["history"].clear()
            st["fail_counts"].clear()
            st["eos_until"] = 0.0
            done = []                    # 'played' below reads this —
                                         # reset must precede selection
            base["history"] = []
            base["eos_remaining_s"] = 0.0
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
                eos = False
                spec = st.get("spec") or {}
                members = spec.get("members") or []
                if members and p["exp_id"] == members[-1] and \
                        spec.get("eos_cooldown_s") is not None:
                    # final member completed — open the end-of-sequence
                    # cooldown; expiry resets progression at next select.
                    # This window REPLACES the inter-summon cooldown so
                    # the two never stack. Legacy groups (no eos field)
                    # keep their original wrap/exhaustion behavior.
                    st["eos_until"] = self._now() + float(
                        spec.get("eos_cooldown_s") or 0)
                    eos = True
                return {"gid": gid, "exp_id": p["exp_id"],
                        "recorded": "completed", "eos": eos}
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
                      "unavailable_until": st["unavailable_until"],
                      "eos_until": st.get("eos_until") or 0.0,
                      "revision": st.get("revision")}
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
                max(0.0, st["unavailable_until"] - now), 1),
            "eos_remaining_s": round(
                max(0.0, (st.get("eos_until") or 0.0) - now), 1),
            "revision": st.get("revision")}
            for gid, st in self._groups.items()}

    def restore(self, snap):
        """Restore persisted state — corrupted entries degrade to
        defaults rather than wedging the engine (the file is the only
        copy; a bad field must not take down unrelated sequences)."""
        def _f(v):
            try:
                return float(v or 0.0)
            except (TypeError, ValueError):
                return 0.0
        for gid, st in (snap or {}).items():
            if not isinstance(st, dict):
                continue
            g = self._g(gid)
            hist = st.get("history")
            g["history"] = [h for h in (hist if isinstance(hist, list)
                                        else [])
                            if isinstance(h, dict) and h.get("exp_id")]
            fc = st.get("fail_counts")
            g["fail_counts"] = {k: int(v) for k, v in
                                (fc.items() if isinstance(fc, dict)
                                 else [])
                                if isinstance(v, (int, float))}
            g["cooldown_until"] = _f(st.get("cooldown_until"))
            g["unavailable_until"] = _f(st.get("unavailable_until"))
            g["eos_until"] = _f(st.get("eos_until"))
            g["revision"] = st.get("revision")
