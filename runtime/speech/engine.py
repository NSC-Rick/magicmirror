"""Speech Recognition Engine — runtime-owned ASR + voice activation.

Responsibilities:
- Own the recognition operating mode: disabled | monitor | armed |
  interaction | suspended (transitions via set_mode — Runtime only).
- Gate tapped PCM frames from the GIE capture provider into the
  recognition provider. One arecord subprocess feeds VAD and ASR —
  no second microphone capture exists.
- Evaluate final transcripts against voice activation rules and
  request experiences through the Experience Director's normal
  interface — never bypassing orchestration or touching media.
- Self-trigger prevention: recognition is inhibited while the mirror
  is talking (playback active, experience running, settling window,
  maintenance, operator suspend); the recognizer buffer is reset on
  every inhibition edge in both directions so stale sound can't leak.

Threading (mirrors the interaction engine contract):
- Provider worker/capture threads call feed_pcm/_on_result only —
  bounded, lock-held for microseconds.
- A `speech-engine` ticker recomputes inhibition; API threads call
  set_mode/update_config/rules — all bounded.
- Completion/activation events publish once via the EventManager.
"""

import logging
import threading
import time
import uuid
from collections import deque

from shared import constants as C
from .providers import make_speech_provider
from .rules import (default_rules, grammar_phrases, match_transcript,
                    normalize_text, validate_rule, validate_rules)
from .sequencer import (ExperienceSequencer, sequence_to_group,
                        sequence_effective_members, validate_sequences)

log = logging.getLogger("runtime.speech")


def _interaction_grammar(spec):
    """Recognition grammar for an interaction session: the union of all
    category phrases, normalized (Vosk grammars take lowercase
    space-separated text)."""
    out = []
    for phrases in ((spec or {}).get("categories") or {}).values():
        for p in phrases or []:
            n = normalize_text(p)
            if n and n not in out:
                out.append(n)
    return out

SPEECH_DEFAULTS = {
    "enabled": True,
    "provider": "auto",          # auto | simulated | vosk
    "mode": "armed",             # disabled|monitor|armed|interaction|suspended
    "model_path": None,          # explicit Vosk model dir
    "models_dir": None,          # scan dir (default <repo>/models)
    "grammar_activation": True,  # constrain recognizer to rule phrases
                                 # while armed (unrestricted in monitor)
    "inhibit_during_playback": True,
    "inhibit_during_experience": True,
    "settle_ms": 800,            # post-playback settling before re-arm
    "activation_cooldown_s": 10, # global post-activation cooldown
    "journal_limit": 200,
    "transcript_history": 50,
    "queue_frames": 60,
    "sample_rate": 16000,
    "channels": 1,
    "endpointer": None,          # Vosk endpointing mode: None|short|
                                 # medium|long|verylong — None keeps
                                 # the recognizer default; tune only
                                 # from measured endpointing_ms data
}

_BOUNDS = {
    "settle_ms": (0, 10000, int),
    "activation_cooldown_s": (0, 3600, int),
    "journal_limit": (10, 2000, int),
    "transcript_history": (5, 500, int),
    "queue_frames": (10, 400, int),
    "sample_rate": (8000, 48000, int),
    "channels": (1, 2, int),
}


def validate_speech_config(cfg):
    """Validate + normalize a speech config dict.
    Returns (clean_cfg, [errors]) — mirrors validate_interaction_config."""
    clean = dict(SPEECH_DEFAULTS)
    errors = []
    cfg = cfg or {}
    clean.update({k: v for k, v in cfg.items() if k in SPEECH_DEFAULTS})
    if clean.get("provider") not in ("auto", "simulated", "vosk"):
        errors.append(f"provider must be auto|simulated|vosk, got "
                      f"{clean.get('provider')!r}")
        clean["provider"] = SPEECH_DEFAULTS["provider"]
    if clean.get("mode") not in C.SPEECH_MODES:
        errors.append(f"mode must be one of {C.SPEECH_MODES}, got "
                      f"{clean.get('mode')!r}")
        clean["mode"] = SPEECH_DEFAULTS["mode"]
    for k, (lo, hi, cast) in _BOUNDS.items():
        v = clean.get(k)
        try:
            v = cast(v)
        except (TypeError, ValueError):
            errors.append(f"{k} must be numeric, got {v!r}")
            v = SPEECH_DEFAULTS[k]
        if not (lo <= v <= hi):
            errors.append(f"{k} out of range {lo}..{hi}, got {v}")
            v = SPEECH_DEFAULTS[k]
        clean[k] = v
    for b in ("enabled", "grammar_activation", "inhibit_during_playback",
              "inhibit_during_experience"):
        clean[b] = bool(clean.get(b))
    ep = clean.get("endpointer")
    if ep is not None:
        ep = str(ep).lower()
        if ep not in ("short", "medium", "long", "verylong"):
            errors.append(f"endpointer must be short|medium|long|"
                          f"verylong, got {clean.get('endpointer')!r}")
            ep = None
        clean["endpointer"] = ep
    return clean, errors


class SpeechEngine:
    """Owns recognition mode, activation rules and the event journal."""

    def __init__(self, provider=None, events_log=None, cfg=None,
                 rules=None, pcm_source=None, playback_active=None,
                 experience_active=None, runtime_state=None,
                 request_activation=None, on_director_event=None,
                 now=None, auto_tick=True, persist_cb=None,
                 groups_state=None, rng=None, sequences=None):
        self._lock = threading.RLock()
        self._events = events_log
        self._director_event = on_director_event
        self._playback_active = playback_active or (lambda: False)
        self._experience_active = experience_active or (lambda: False)
        self._runtime_state = runtime_state or (lambda: None)
        self._request_activation = request_activation or (
            lambda exp_id, ctx=None: {"outcome": "rejected",
                                      "reason": "no_director"})
        self._now = now or time.time
        self._persist_cb = persist_cb
        self._cfg, self._cfg_errors = validate_speech_config(cfg)
        if not self._cfg["enabled"]:
            self._cfg["mode"] = "disabled"
        self.mode = self._cfg["mode"]

        # activation rules — validated; invalid entries never arm
        self._rules, self._rule_errors = validate_rules(
            rules if rules is not None else default_rules())

        self.provider = provider or make_speech_provider(
            self._cfg, pcm_source=pcm_source)
        self.provider.on_result = self._on_result
        self.provider.on_error = self._on_error
        if self._cfg["enabled"]:
            self.provider.open()
            self._push_grammar()
        self._pcm_source = pcm_source      # the GIE capture provider
        if pcm_source is not None:
            pcm_source.on_pcm = self.feed_pcm

        self._inhibited = False
        self._inhibition_reason = None
        self._isession = None           # active interaction session —
                                        # scene-scoped response recog.
        self._last_playback_at = 0.0
        self._was_playing = False
        self._utterance_open = False
        self._cooldown_until = 0.0         # global post-activation hold
        self._rule_cooldowns = {}          # rule_id -> until
        self._active_activation = None
        self._last_partial = None
        self._last_final = None
        self._last_match = None            # last match/reject outcome
        self._transcripts = deque(
            maxlen=self._cfg["transcript_history"])
        self._journal = deque(maxlen=self._cfg["journal_limit"])
        self._counters = {"frames": 0, "dropped_frames": 0,
                          "partials": 0, "finals": 0,
                          "activations": 0, "rejections": 0}
        self._last_event = None
        # experience sequencing (P1b) — group-bearing rules resolve
        # their target through the sequencer: ordered/random member
        # selection, completion history, cooldowns, theatrical
        # unavailability. Persisted snapshot rides inside .speech.json.
        self._sequencer = ExperienceSequencer(now=self._now, rng=rng)
        if groups_state:
            self._sequencer.restore(groups_state)
        # standalone summoning sequences (summoning MVP) — first-class
        # entities referenced by rules via sequence_id; runtime state
        # (history/cooldowns) lives in the same sequencer snapshot as
        # legacy groups, keyed by sequence id
        self._sequences, self._seq_errors = validate_sequences(
            sequences or [])
        # last-computed merged view for /speech/sequences — served when
        # the engine lock is momentarily held by an activation (the
        # director start path can block on subsystem calls); writes
        # rebuild it while they already hold the lock
        self._sequences_cache = []
        self._refresh_sequences_cache()
        self._stop = threading.Event()
        self._ticker = None
        if auto_tick:
            self._ticker = threading.Thread(
                target=self._tick_loop, daemon=True,
                name="speech-engine")
            self._ticker.start()

    # -- event publication -----------------------------------------------------
    def _emit(self, etype, data=None):
        data = dict(data or {})
        self._last_event = {"type": etype, "ts": self._now(),
                            "data": data}
        if self._events:
            try:
                self._events.log(etype, f"speech: {etype}",
                                 source="speech", data=data)
            except Exception:
                pass
        if self._director_event:
            try:
                self._director_event({"type": etype, "data": data,
                                      "ts": self._now()})
            except Exception:
                pass

    def _record_journal(self, outcome, entry):
        entry = {"id": uuid.uuid4().hex[:10], "ts": self._now(),
                 "outcome": outcome, "mode": self.mode, **entry}
        self._journal.append(entry)
        return entry

    # -- inhibition --------------------------------------------------------------
    def _check_inhibition(self):
        """Why recognition is currently inhibited, or None. Ordered by
        operator-intent first, then hardware reality."""
        if self.mode == C.SPEECH_MODE_DISABLED:
            return "disabled"
        if self.mode == C.SPEECH_MODE_SUSPENDED:
            return "operator_suspended"
        st = self._runtime_state()
        if st == C.STATE_MAINTENANCE:
            return "maintenance"
        # In interaction mode a Director experience is EXPECTED to be
        # running and the listening visual may be playing — neither
        # inhibits. The post-playback settle window still applies (it
        # suppresses the character's dialogue tail); the session's own
        # listening gate decides when frames may reach the recognizer.
        itx = self.mode == C.SPEECH_MODE_INTERACTION
        if self._cfg["inhibit_during_experience"] and not itx and \
                self._experience_active():
            return "experience_active"
        if self._cfg["inhibit_during_playback"]:
            if not itx and self._playback_active():
                return "playback_active"
            settle_s = self._cfg["settle_ms"] / 1000.0
            if (self._now() - self._last_playback_at) < settle_s:
                return "settling"
        return None

    def _tick(self):
        with self._lock:
            # playback edge → settling clock (covers backends that never
            # emit a terminal event the Runtime can relay)
            playing = bool(self._playback_active())
            if self._was_playing and not playing:
                self._last_playback_at = self._now()
            self._was_playing = playing
            reason = self._check_inhibition()
            was, prev_reason = self._inhibited, self._inhibition_reason
            self._inhibited = reason is not None
            self._inhibition_reason = reason
            if self._inhibited != was or reason != prev_reason:
                self.provider.reset()      # no stale audio across edges
                if self._inhibited:
                    self._emit("speech.inhibited", {"reason": reason})
                else:
                    self._emit("speech.resumed", {})

    def _tick_loop(self):
        while not self._stop.wait(0.05):
            try:
                self._tick()
            except Exception:
                pass

    def tick(self):
        self._tick()

    def notify_playback_event(self, kind=""):
        """Runtime relays terminal media/audio playback events — marks
        the start of the post-playback settling window."""
        self._last_playback_at = self._now()

    def recognizing(self):
        return self.mode in C.SPEECH_RECOGNIZING_MODES and \
            not self._inhibited

    # -- PCM intake (capture thread — bounded work only) ---------------------------
    def feed_pcm(self, chunk):
        with self._lock:
            self._counters["frames"] += 1
            if not self.recognizing() or self._session_gated():
                self._counters["dropped_frames"] += 1
                return
        self.provider.feed_pcm(chunk)

    def _session_gated(self):
        """Interaction sessions only accept audio while the GIE's
        listening window is open — the character's own dialogue during
        the armed/suppressed phase can never reach the recognizer.
        The gate is an attribute read, never a blocking call."""
        s = self._isession
        if self.mode != C.SPEECH_MODE_INTERACTION or not s:
            return False
        gate = s.get("listening")
        return bool(gate) and not gate()

    # -- provider callbacks (worker thread — bounded work only) ---------------------
    def _on_result(self, kind, res):
        with self._lock:
            res = dict(res or {})
            res["ts"] = self._now()
            if kind == "partial":
                self._counters["partials"] += 1
                if not self._utterance_open and res.get("text"):
                    self._utterance_open = True
                    self._emit("speech.started", {})
                self._last_partial = res
                self._emit("speech.recognition.partial", res)
                if res.get("text") and \
                        self.mode != C.SPEECH_MODE_INTERACTION:
                    self._evaluate(res["text"], res.get("confidence"),
                                   partial=True)
                return
            self._counters["finals"] += 1
            if self._utterance_open:
                self._emit("speech.ended", {"text": res.get("text")})
            self._utterance_open = False
            self._last_final = res
            if res.get("text"):
                self._transcripts.append(res)
            self._emit("speech.recognition.final", res)
            if res.get("text"):
                if self.mode == C.SPEECH_MODE_INTERACTION:
                    # session classification replaces global rule
                    # evaluation — armed-mode activations cannot fire
                    # inside an interaction
                    self._classify_interaction(
                        res["text"], res.get("confidence"),
                        res.get("latency_ms"),
                        timing={k: res.get(k) for k in
                                ("first_partial_ms", "speech_dur_ms",
                                 "endpointing_ms")})
                else:
                    self._evaluate(res["text"], res.get("confidence"),
                                   partial=False)

    def _on_error(self, info):
        with self._lock:
            self._emit("speech.recognition.error", dict(info or {}))

    # -- activation evaluation ------------------------------------------------------
    def _evaluate(self, text, confidence=None, partial=False,
                  dry_run=False):
        normalized = normalize_text(text)
        if not normalized:
            return {"matched": False, "normalized": ""}
        best = None
        for rule in sorted(self._rules,
                           key=lambda r: -r.get("priority", 0)):
            if not rule.get("enabled"):
                continue
            m = match_transcript(rule, normalized)
            if m["matched"]:
                best = (rule, m)
                break
        if not best:
            return {"matched": False, "normalized": normalized}
        rule, m = best
        base = {"rule_id": rule["id"], "rule_name": rule["name"],
                "experience_id": rule["experience_id"],
                "text": text, "normalized": normalized,
                "score": m["score"], "phrase": m["phrase"],
                "confidence": confidence, "partial": partial}
        if partial and not rule.get("allow_partial"):
            return {"matched": True, "activated": False,
                    "reason": "partial", **base}
        reason = self._eligibility(rule, confidence)
        if reason:
            return self._reject_activation(base, reason, dry_run)
        # experience sequencing — a rule resolves WHICH encounter
        # launches here. Two shapes share the sequencer: a legacy
        # inline `group` spec, or a standalone sequence referenced by
        # sequence_id. Selection evidence rides the events so Run
        # Reports show candidates, reason, history and cooldown.
        sel = None
        seq = None
        group = rule.get("group")
        if rule.get("sequence_id"):
            spec = self._sequences.get(rule["sequence_id"])
            if spec is None:
                return self._reject_activation(
                    base, "sequence_missing", dry_run)
            if not spec.get("enabled"):
                return self._reject_activation(
                    base, "sequence_disabled", dry_run)
            group = sequence_to_group(spec)
            seq = {"id": spec["id"], "name": spec["name"],
                   "revision": spec["revision"],
                   "length": len(sequence_effective_members(spec)),
                   "terminal_experience_id":
                       spec.get("terminal_experience_id")}
        if group:
            sel = self._sequencer.select(group)
            base["group"] = sel
            if seq is not None:
                seq["position"] = len(sel.get("history") or [])
                seq["terminal"] = bool(
                    seq.get("terminal_experience_id") and
                    sel["selected"] == seq["terminal_experience_id"])
                base["sequence"] = seq
            if sel["selected"] is None:
                return self._reject_activation(
                    base, f"sequence_{sel['reason']}"
                    if seq is not None else f"group_{sel['reason']}",
                    dry_run)
            target = sel["selected"]
            base["experience_id"] = target
        else:
            target = rule["experience_id"]
        if dry_run:
            return {"matched": True, "activated": False,
                    "would_activate": True, **base}
        self._last_match = {"matched": True, **base}
        self._emit("speech.activation.matched", base)
        result = self._request_activation(
            target,
            {"rule_id": rule["id"], "scene_id": rule["scene_id"],
             "normalized": normalized, "confidence": confidence,
             "score": m["score"],
             "group_id": (sel or {}).get("group_id"),
             "theatrical": bool((sel or {}).get("theatrical")),
             "sequence": seq})
        result = result or {}
        if result.get("outcome") == "activated":
            now = self._now()
            self._cooldown_until = now + \
                self._cfg["activation_cooldown_s"]
            self._rule_cooldowns[rule["id"]] = now + rule["cooldown_s"]
            self._active_activation = {
                "rule_id": rule["id"],
                "experience_id": target,
                "exec_id": result.get("exec_id"), "at": now}
            if sel:
                # sequence bookkeeping — the pending member only lands
                # in history when the execution completes (see
                # handle_exec_event); the theatrical unavailable exp
                # gets its own re-trigger guard, never consumes
                self._sequencer.note_activated(
                    sel["group_id"], target, result.get("exec_id"),
                    theatrical=sel.get("theatrical"))
                if sel.get("theatrical"):
                    self._sequencer.mark_unavailable_shown(
                        sel["group_id"],
                        (group or {}).get(
                            "unavailable_cooldown_s", 120))
                self._persist()
            self._counters["activations"] += 1
            self._record_journal(
                "activated", {**base,
                              "exec_id": result.get("exec_id")})
            return {"matched": True, "activated": True,
                    "exec_id": result.get("exec_id"), **base}
        reason = result.get("reason") or "director_rejected"
        self._last_match = {"matched": True, "reason": reason, **base}
        self._counters["rejections"] += 1
        self._emit("speech.activation.rejected",
                   {**base, "reason": reason,
                    "detail": result.get("message")})
        self._record_journal("rejected", {**base, "reason": reason})
        return {"matched": True, "activated": False, "reason": reason,
                **base}

    def _reject_activation(self, base, reason, dry_run=False):
        """Shared rejection path — last-match bookkeeping, bounded
        journal/event records (these spawn voice_activation report
        records without creating experience runs)."""
        self._last_match = {"matched": True, "reason": reason, **base}
        if not dry_run:
            self._counters["rejections"] += 1
            self._emit("speech.activation.rejected",
                       {**base, "reason": reason})
            self._record_journal("rejected", {**base, "reason": reason})
        return {"matched": True, "activated": False,
                "reason": reason, **base}

    def _eligibility(self, rule, confidence):
        """Everything between 'phrase matched' and 'director.start' —
        returns a rejection reason or None."""
        if self._inhibited:
            return f"inhibited:{self._inhibition_reason}"
        if self.mode != C.SPEECH_MODE_ARMED:
            return f"mode:{self.mode}"
        req = rule.get("required_state")
        if req:
            cur = (self._runtime_state() or "unknown").lower()
            allowed = [s.lower() for s in req]
            if "any" not in allowed and cur not in allowed:
                return f"state:{cur}"
        cmin = rule.get("confidence_min")
        if cmin is not None and confidence is not None and \
                confidence < cmin:
            return "confidence"
        now = self._now()
        if now < self._cooldown_until or \
                now < self._rule_cooldowns.get(rule["id"], 0.0):
            return "cooldown"
        return None

    # -- experience sequencing: terminal feedback ------------------------------------
    def handle_exec_event(self, entry):
        """Runtime event-bus feed — experience terminal events resolve
        pending group activations. 'completed' consumes the encounter
        (history + group cooldown); aborted/faulted do NOT silently
        consume — the member stays next unless it keeps failing."""
        t = (entry or {}).get("event_type")
        outcome = {"experience_completed": "completed",
                   "experience_aborted": "aborted",
                   "experience_faulted": "faulted"}.get(t)
        if outcome is None:
            return
        eid = ((entry or {}).get("data") or {}).get("exec_id")
        if not eid:
            return
        with self._lock:
            res = self._sequencer.note_terminal(eid, outcome)
            if not res:
                return
            if res["recorded"] == "completed" and not res.get("eos"):
                # inter-summon cooldown — skipped when the completed
                # member closed the sequence (the eos window governs
                # instead, so the two never stack)
                grp = self._group_cfg(res["gid"])
                self._sequencer.mark_completed(
                    res["gid"], (grp or {}).get("cooldown_s", 0))
            self._emit("speech.sequence_updated", {
                "group_id": res["gid"],
                "experience_id": res["exp_id"],
                "exec_id": eid, "outcome": outcome,
                "recorded": res["recorded"],
                "end_of_sequence": bool(res.get("eos"))})
            self._persist()

    def _group_cfg(self, gid):
        # inline rule groups first, then standalone sequences (a
        # sequence id IS a group id inside the sequencer)
        grp = next((r["group"] for r in self._rules
                    if (r.get("group") or {}).get("id") == gid), None)
        if grp is not None:
            return grp
        spec = self._sequences.get(gid)
        return sequence_to_group(spec) if spec else None

    def reset_group_history(self, group_id=None):
        """Operator reset — clears encounter history AND cooldowns (all
        groups/sequences or one). Refused while a sequence run is in
        flight: the pending exec's terminal event would resolve against
        a wiped state. Persists so restart preserves the reset."""
        with self._lock:
            stat = self._sequencer.status()
            pending = (stat.get(group_id) or {}).get("pending") \
                if group_id is not None else next(
                    (s["pending"] for s in stat.values()
                     if s.get("pending")), None)
            if pending:
                return {"reset": False, "group_id": group_id,
                        "reason": "run_active",
                        "pending": pending}
            self._sequencer.reset(group_id)
            self._emit("speech.sequence_reset",
                       {"group_id": group_id})
            self._persist()
            return {"reset": True, "group_id": group_id}

    def group_status(self):
        with self._lock:
            return self._sequencer.status()

    # -- summoning sequences (standalone entities) ------------------------------
    def _sequences_view(self):
        """Specs merged with live progression state — caller holds the
        lock (or is in __init__)."""
        stat = self._sequencer.status()
        refs = {}
        for r in self._rules:
            sid = r.get("sequence_id")
            if sid:
                refs.setdefault(sid, []).append(r["id"])
        out = []
        for spec in self._sequences.values():
            members = sequence_effective_members(spec)
            st = stat.get(spec["id"]) or {}
            history = st.get("history") or []
            done = [m for m in members if m in set(history)]
            nxt = next((m for m in members
                        if m not in set(history)), None)
            pending = st.get("pending")
            eos = st.get("eos_remaining_s") or 0
            cd = st.get("cooldown_remaining_s") or 0
            if pending:
                phase = "running"
            elif not spec.get("enabled"):
                phase = "disabled"
            elif eos > 0:
                phase = "end_of_sequence_cooldown"
            elif cd > 0:
                phase = "cooldown"
            elif nxt is None:
                phase = "exhausted"   # only reachable for legacy
                                      # specs — sequences reset
                                      # after eos expiry
            else:
                phase = "ready"
            out.append({**spec,
                        "referenced_by": refs.get(spec["id"], []),
                        "state": {
                            "position": len(done),
                            "length": len(members),
                            "last_completed": history[-1]
                                if history else None,
                            "next": nxt,
                            "pending": pending,
                            "cooldown_remaining_s": cd,
                            "eos_remaining_s": eos,
                            "completed": nxt is None,
                            "status": phase,
                            "state_revision": st.get("revision")}})
        return out

    def _refresh_sequences_cache(self):
        self._sequences_cache = self._sequences_view()

    def sequences(self):
        """Sequence specs + live progression for Studio/Remote.

        The engine lock is held across activation evaluation — and
        request_activation runs the director start path, which can
        block on subsystem calls for bounded periods. A management
        read must never stall that long: bound the wait and serve the
        last computed view (writes keep it current) instead of timing
        out the Studio proxy."""
        if not self._lock.acquire(timeout=0.75):
            return self._sequences_cache
        try:
            self._refresh_sequences_cache()
            return self._sequences_cache
        finally:
            self._lock.release()

    def set_sequences(self, seqs):
        clean, errors = validate_sequences(seqs)
        if errors:
            return {"errors": errors}
        with self._lock:
            # a bulk replace that would drop a referenced sequence gets
            # the same protection as delete — no orphaned rules
            refs = {r["sequence_id"] for r in self._rules
                    if r.get("sequence_id")}
            dropped = refs - set(clean)
            if dropped:
                return {"errors": [
                    f"sequence '{sid}' is referenced by a voice rule "
                    "and cannot be removed" for sid in
                    sorted(dropped)]}
            self._sequences = clean
            self._refresh_sequences_cache()
            self._persist()
            return {"sequences": list(clean.values()),
                    "count": len(clean)}

    def upsert_sequence(self, spec):
        from .sequencer import validate_sequence
        c, errs = validate_sequence(spec)
        if errs:
            return {"errors": errs}
        with self._lock:
            old = self._sequences.get(c["id"])
            # revision auto-bump: any spec change (excluding the
            # revision field itself) increments it — deterministic for
            # run reports and remote display
            if old is not None:
                sig = {k: v for k, v in c.items() if k != "revision"}
                old_sig = {k: v for k, v in old.items()
                           if k != "revision"}
                c["revision"] = (old.get("revision") or 0) + 1 \
                    if sig != old_sig else old.get("revision")
            self._sequences[c["id"]] = c
            self._refresh_sequences_cache()
            self._persist()
            return {"sequence": c, "revision": c["revision"]}

    def delete_sequence(self, sid):
        with self._lock:
            if sid not in self._sequences:
                return {"deleted": False, "reason": "not_found"}
            refs = [r["id"] for r in self._rules
                    if r.get("sequence_id") == sid]
            if refs:
                # referenced by active rules — refusing is cheaper than
                # an orphan that rejects every summon
                return {"deleted": False, "reason": "referenced",
                        "rules": refs}
            del self._sequences[sid]
            self._refresh_sequences_cache()
            self._persist()
            return {"deleted": True, "id": sid}

    # -- interaction sessions (reserved 'interaction' mode) -------------------------
    def begin_interaction(self, spec=None, session=None, exec_id=None,
                          on_classify=None, listening=None,
                          on_unmatched=None):
        """Open a scene-scoped response-recognition session.

        The reserved 'interaction' mode suspends the global activation
        rules and grammar for the session's own category vocabulary;
        the previous mode and grammar restore on end_interaction. The
        mode change is deliberately NOT persisted — a restart must
        never resurrect a stale session. `listening` is an attribute-
        read gate (GIE state) deciding when frames reach the
        recognizer; `on_classify(session, category, meta)` is invoked
        on confident, unambiguous category matches — it must be
        lock-free (the InteractionSubsystem queues onto the GIE)."""
        with self._lock:
            if self._isession:
                self._end_interaction_locked("superseded")
            if not self._cfg["enabled"]:
                return {"started": False, "reason": "disabled"}
            if self.mode in (C.SPEECH_MODE_DISABLED,
                             C.SPEECH_MODE_SUSPENDED):
                return {"started": False, "reason": f"mode:{self.mode}"}
            prev = self.mode
            self._isession = {
                "spec": spec or {}, "session": session,
                "exec_id": exec_id, "on_classify": on_classify,
                "on_unmatched": on_unmatched,
                "listening": listening, "restore_mode": prev,
                "started_at": self._now()}
            self.mode = C.SPEECH_MODE_INTERACTION
            self._utterance_open = False
            self.provider.reset()
            self._push_grammar()
            self._emit("speech.interaction.session_started",
                       {"session": session, "exec_id": exec_id,
                        "from": prev, "spec": spec or {},
                        "grammar": _interaction_grammar(spec or {})})
            return {"started": True, "mode": self.mode,
                    "restore_mode": prev}

    def end_interaction(self, reason="ended"):
        with self._lock:
            return self._end_interaction_locked(reason)

    def _end_interaction_locked(self, reason="ended"):
        """Close the session and restore the prior recognition mode +
        grammar. If the operator changed the mode externally, don't
        fight it — grammar/reset still realign."""
        s = self._isession
        if not s:
            return {"ended": False}
        self._isession = None
        if self.mode == C.SPEECH_MODE_INTERACTION:
            restored = s.get("restore_mode")
            self.mode = restored if restored in C.SPEECH_MODES \
                else C.SPEECH_MODE_ARMED
        self._utterance_open = False
        self.provider.reset()
        self._push_grammar()
        self._emit("speech.interaction.session_ended",
                   {"session": s.get("session"), "reason": reason,
                    "exec_id": s.get("exec_id"),   # exec ownership —
                    "restored_mode": self.mode})   # the record must
                                                   # see this event
        return {"ended": True, "restored_mode": self.mode}

    def _classify_interaction(self, text, confidence=None,
                              latency_ms=None, timing=None):
        """Score a final transcript against the session's response
        categories.

        Longest matching phrase wins — a longer negative phrase
        ("i have not") outranks a shorter affirmative prefix ("i have"),
        so negation is handled by vocabulary, not by heuristics. A tie
        between DIFFERENT categories is ambiguous and classifies
        nothing; low-confidence and unmatched transcripts report an
        unmatched diagnostic and the session keeps listening."""
        s = self._isession
        if not s:
            return
        normalized = normalize_text(text)
        if not normalized:
            return
        spec = s["spec"]
        base = {"session": s.get("session"),
                "exec_id": s.get("exec_id"),
                "text": text, "normalized": normalized,
                "confidence": confidence, "latency_ms": latency_ms,
                "timing": timing or {}}
        best = []                    # ((words, score), category, phrase)
        for cat, phrases in (spec.get("categories") or {}).items():
            pseudo = {"phrase": None, "phrases": phrases,
                      "match": spec.get("match") or "contains",
                      "fuzzy_threshold":
                          spec.get("fuzzy_threshold", 0.8)}
            m = match_transcript(pseudo, normalized)
            if m["matched"]:
                words = len((m["phrase"] or "").split())
                best.append(((words, m["score"]), cat, m["phrase"]))
        def _unmatched(data):
            self._emit("speech.interaction.unmatched", data)
            cb = s.get("on_unmatched")
            if cb:
                try:                    # lock-free handoff, same
                    cb(s.get("session"), data)   # contract as
                except Exception:                # on_classify
                    pass
        if not best:
            _unmatched({**base, "reason": "no_match", "candidates": []})
            return
        best.sort(key=lambda b: b[0], reverse=True)
        top = best[0]
        # candidate evidence — which categories the transcript scored
        # against, so a report can show WHY 'yes' was/wasn't affirmative
        base["candidates"] = [
            {"category": b[1], "phrase": b[2], "score": b[0][1],
             "words": b[0][0]} for b in best[:4]]
        tied = {b[1] for b in best
                if b[0] == top[0] and b[1] != top[1]}
        if tied:
            _unmatched({**base, "reason": "ambiguous",
                        "categories": sorted(tied | {top[1]})})
            return
        cmin = spec.get("confidence_min")
        if cmin is not None and confidence is not None and \
                confidence < cmin:
            _unmatched({**base, "reason": "confidence",
                        "category": top[1], "phrase": top[2],
                        "confidence_min": cmin})
            return
        self._emit("speech.interaction.matched",
                   {**base, "category": top[1], "phrase": top[2],
                    "score": top[0][1]})
        cb = s.get("on_classify")
        if cb:
            try:
                cb(s.get("session"), top[1],
                   {"text": text, "normalized": normalized,
                    "phrase": top[2], "confidence": confidence,
                    "score": top[0][1], "exec_id": s.get("exec_id"),
                    "latency_ms": latency_ms,
                    "timing": timing or {}})
            except Exception:
                pass

    # -- diagnostics surface ---------------------------------------------------------
    def test_match(self, text):
        """Dry-run the rule set against text — never launches an
        experience. Returns per-rule verdicts so commissioning shows
        both 'matched' and 'why it would/wouldn't activate'."""
        with self._lock:
            normalized = normalize_text(text)
            verdicts = []
            for rule in self._rules:
                m = match_transcript(rule, normalized) \
                    if rule.get("enabled") else \
                    {"matched": False, "score": 0.0, "phrase": None}
                reason = None
                if m["matched"]:
                    reason = self._eligibility(
                        rule, self._last_final
                        and self._last_final.get("confidence"))
                verdicts.append({
                    "rule_id": rule["id"], "name": rule["name"],
                    "enabled": rule["enabled"], "matched": m["matched"],
                    "score": m["score"], "phrase": m["phrase"],
                    "eligible": reason is None and m["matched"],
                    "reason": reason})
            winner = next((v for v in verdicts
                           if v["matched"]), None)
            return {"text": text, "normalized": normalized,
                    "mode": self.mode, "inhibited": self._inhibited,
                    "inhibition_reason": self._inhibition_reason,
                    "matched": bool(winner),
                    "would_activate": bool(winner and winner["eligible"]),
                    "verdicts": verdicts}

    # -- control surface -------------------------------------------------------------
    def set_mode(self, mode):
        with self._lock:
            if mode not in C.SPEECH_MODES:
                return {"error": f"unknown mode '{mode}'",
                        "modes": C.SPEECH_MODES}
            prev = self.mode
            if mode == prev:
                return {"mode": self.mode, "changed": False}
            if self._isession and mode != C.SPEECH_MODE_INTERACTION:
                self._end_interaction_locked("mode_changed")
            self.mode = mode
            if self.mode == C.SPEECH_MODE_DISABLED:
                self._utterance_open = False
            self.provider.reset()          # no stale audio across modes
            self._push_grammar()
            self._emit("speech.mode_changed",
                       {"from": prev, "to": mode})
            self._persist()
            return {"mode": self.mode, "changed": True, "previous": prev,
                    "inhibited": self._inhibited,
                    "inhibition_reason": self._inhibition_reason}

    def update_config(self, cfg):
        clean, errors = validate_speech_config({**self._cfg, **(cfg or {})})
        applied = {}
        for k in SPEECH_DEFAULTS:
            if k in (cfg or {}) and clean[k] != self._cfg.get(k):
                self._cfg[k] = clean[k]
                applied[k] = clean[k]
        if "mode" in applied:
            prev, self.mode = self.mode, self._cfg["mode"]
            self.provider.reset()
            self._push_grammar()
            self._emit("speech.mode_changed",
                       {"from": prev, "to": self.mode})
        elif "grammar_activation" in applied:
            self._push_grammar()
        if applied:
            self._persist()
        out = {"applied": applied}
        if errors:
            out["errors"] = errors
        return out

    def _persist(self):
        if self._persist_cb:
            try:
                self._persist_cb({"config": dict(self._cfg),
                                  "mode": self.mode,
                                  "rules": list(self._rules),
                                  "sequences":
                                      list(self._sequences.values()),
                                  # encounter history/cooldowns survive
                                  # restart — reset is an operator act
                                  "groups":
                                      self._sequencer.snapshot()})
            except Exception:
                pass

    # -- rules -------------------------------------------------------------------------
    def rules(self):
        return [dict(r) for r in self._rules]

    def set_rules(self, rules):
        clean, errors = validate_rules(rules)
        if errors:
            return {"errors": errors}
        with self._lock:
            self._rules = clean
            self._rule_cooldowns = {
                k: v for k, v in self._rule_cooldowns.items()
                if k in {r["id"] for r in clean}}
            self._refresh_sequences_cache()   # referenced_by derives
            self._push_grammar()              # from rules
            self._persist()
        return {"rules": self.rules(), "count": len(clean)}

    def upsert_rule(self, rule):
        c, errs = validate_rule(rule)
        if errs:
            return {"errors": errs}
        rules = [r for r in self._rules if r["id"] != c["id"]] + [c]
        return self.set_rules(rules)

    def delete_rule(self, rule_id):
        rules = [r for r in self._rules if r["id"] != rule_id]
        if len(rules) == len(self._rules):
            return {"deleted": False}
        self.set_rules(rules)
        return {"deleted": True, "id": rule_id}

    def _push_grammar(self):
        if not self._cfg["enabled"]:
            return
        if self.mode == C.SPEECH_MODE_INTERACTION and self._isession:
            self.provider.set_grammar(
                _interaction_grammar(self._isession["spec"]))
        elif self._cfg["grammar_activation"] and \
                self.mode == C.SPEECH_MODE_ARMED:
            self.provider.set_grammar(grammar_phrases(self._rules))
        else:
            self.provider.set_grammar(None)

    # -- transcript/journal maintenance --------------------------------------------------
    def clear_transcripts(self):
        with self._lock:
            self._last_partial = None
            self._last_final = None
            self._transcripts.clear()
            return {"cleared": True}

    def clear_journal(self):
        with self._lock:
            self._journal.clear()
            return {"cleared": True}

    def journal(self, limit=100):
        with self._lock:
            return list(self._journal)[-limit:]

    # -- status / health / shutdown -------------------------------------------------------
    def status(self):
        with self._lock:
            return {
                "enabled": self._cfg["enabled"],
                "mode": self.mode,
                "modes": C.SPEECH_MODES,
                "listening": self.recognizing(),
                "inhibited": self._inhibited,
                "inhibition_reason": self._inhibition_reason,
                "suppressed": self._inhibited,
                "provider": self.provider.status(),
                "rules": self.rules(),
                "interaction_session": (
                    {"session": self._isession.get("session"),
                     "exec_id": self._isession.get("exec_id"),
                     "categories": sorted(
                         (self._isession["spec"].get("categories")
                          or {}).keys())}
                    if self._isession else None),
                "utterance_open": self._utterance_open,
                "last_partial": self._last_partial,
                "last_final": self._last_final,
                "last_match": self._last_match,
                "last_activation": self._active_activation,
                "transcripts": list(self._transcripts),
                "journal_size": len(self._journal),
                "counters": dict(self._counters),
                "groups": self._sequencer.status(),
                "cooldown_until": self._cooldown_until,
                "config_errors": self._cfg_errors,
                "rule_errors": self._rule_errors,
                "sequence_errors": self._seq_errors,
                "config": dict(self._cfg),
                "last_event": self._last_event}

    def health(self):
        p = self.provider.status()
        return {"enabled": self._cfg["enabled"], "mode": self.mode,
                "inhibited": self._inhibited,
                "inhibition_reason": self._inhibition_reason,
                "provider": p.get("provider"),
                "simulated": p.get("simulated"),
                "provider_available": p.get("vosk_installed",
                                            p.get("simulated")),
                "model_state": p.get("model_state"),
                "model_path": p.get("model_path"),
                "capturing": self._frames_flowing(),
                "queue_depth": p.get("queue_depth"),
                "dropped_frames": p.get("dropped_frames"),
                "finals": self._counters["finals"],
                "activations": self._counters["activations"],
                "last_result_at": p.get("last_result_at"),
                "last_latency_ms": p.get("last_latency_ms"),
                "config_errors": self._cfg_errors,
                "last_error": p.get("last_error"),
                "last_event": self._last_event}

    def _frames_flowing(self):
        """Is tapped audio actually arriving from the capture provider?"""
        src = self._pcm_source
        if src is None:
            return None                     # scripted-only feed
        try:
            return bool(src.capturing())
        except Exception:
            return None

    def shutdown(self):
        self._stop.set()
        try:
            self.provider.close()
        except Exception:
            pass
        if self._pcm_source is not None and \
                getattr(self._pcm_source, "on_pcm", None) is self.feed_pcm:
            self._pcm_source.on_pcm = None
