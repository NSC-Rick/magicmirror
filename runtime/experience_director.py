"""Experience Director — master orchestration layer.

Executes declarative experience definitions (Experience -> Scenes -> Cues,
shared/experience_contract.py) against pluggable subsystem adapters.

Execution model: non-blocking. A monotonic clock (injectable for
deterministic rehearsal/tests) drives tick(); incoming normalized events
drive event/condition triggers. Each execution has a unique exec_id and a
generation counter — cancelled-scene acknowledgments are ignored via
generation + correlation checks.
"""

import queue
import random
import threading
import time
import uuid

from shared.experience_contract import (
    EXPERIENCE_STAGES, cue_defaults, cue_resource,
    cue_type, eval_condition, validate_definition)
from shared.execution_report import definition_hash

CUE_PENDING, CUE_SCHED, CUE_DISP, CUE_DONE = (
    "pending", "scheduled", "dispatched", "completed")
CUE_FAILED, CUE_CANCELLED, CUE_SKIPPED = ("failed", "cancelled", "skipped")
TERMINAL_CUE = {CUE_DONE, CUE_FAILED, CUE_CANCELLED, CUE_SKIPPED}

PRESENCE_ABSENT, PRESENCE_CANDIDATE = "absent", "candidate"
PRESENCE_PRESENT, PRESENCE_DEPARTING = "present", "departing"


class DirectorError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ adapters
class SubsystemAdapter:
    """Uniform subsystem surface. execute() dispatches a cue and returns
    (acknowledged: bool, info: str). ack != executed — completion is
    decided by the cue's completion policy (ack/duration/event/adapter)."""
    name = "subsystem"
    simulated = False

    def available(self):
        return True

    def capabilities(self):
        return set()

    def execute(self, cue, ctx):
        raise NotImplementedError

    def cancel(self, cue):
        pass

    def is_done(self, cue):
        return None                       # None = subsystem can't report

    def safe_state(self):
        pass


class SimulatedSubsystem(SubsystemAdapter):
    """Recording simulation adapter — clearly labeled simulated; used for
    rehearsal, unit tests and not-yet-implemented subsystems (audio/voice).
    Auto-completes 'adapter'-tracked cues after params.sim_duration_ms."""

    def __init__(self, name, unavailable=False):
        self.name = name
        self.simulated = True
        self.dispatched = []              # [{cue, at}]
        self._unavailable = unavailable
        self.fail_next = False            # test hook
        self._done_at = {}                # cue.id -> completion time
        self._pending_adapter = set()     # adapter cues with no clock
        self._now = time.monotonic

    def set_clock(self, now):
        self._now = now

    def available(self):
        return not self._unavailable

    def capabilities(self):
        return {self.name}

    def execute(self, cue, ctx):
        if self._unavailable:
            return False, "subsystem unavailable"
        if self.fail_next:
            self.fail_next = False
            return False, "injected failure"
        self.dispatched.append({"cue": dict(cue), "at": self._now()})
        dur = (cue.get("params") or {}).get("sim_duration_ms")
        if dur is not None:
            self._done_at[cue["id"]] = self._now() + dur / 1000.0
        elif (cue.get("completion") or {}).get("type") == "adapter":
            # no simulated clock — the cue waits on an injected
            # terminal event (signal()), mirroring how the real
            # adapter reads the media tracker / audio engine
            self._pending_adapter.add(cue["id"])
        return True, "simulated ack"

    def is_done(self, cue):
        t = self._done_at.get(cue["id"])
        return None if t is None else self._now() >= t

    def signal(self, etype):
        """Injected terminal event (playback_completed & friends) —
        adapter-tracked cues with no sim clock complete now; the
        event IS the observed end-state in rehearsal."""
        for cid in self._pending_adapter:
            self._done_at[cid] = self._now()
        self._pending_adapter.clear()

    def safe_state(self):
        self.dispatched.append({"cue": {"id": "_safe_", "type": "safe"},
                                "at": self._now()})


# ------------------------------------------------------------------ director
class ExperienceDirector:
    def __init__(self, subsystems, events, now=None, device_id=None,
                 rng_seed=None, auto_thread=True):
        self.subsystems = dict(subsystems or {})
        self.events = events
        self.now = now or time.monotonic
        self._auto_thread = auto_thread
        self.device_id = device_id
        self._seed = rng_seed
        self._defs = {}                    # exp_id -> deployed definition
        self._defs_hash = {}               # exp_id -> definition hash
        self._exec = None                  # active execution state
        self._lock = threading.RLock()
        self._seen_events = []             # bounded dedup buffer
        self._seen_set = set()
        self._cooldown_until = 0.0
        self._manual_hold = False          # manual override suspends auto
        self._presence = {"state": PRESENCE_ABSENT, "since": 0.0,
                          "last_hit": -1e9, "present_ms": 0.0,
                          "proximity": None}
        self._sensor_cfg = {"confirm_ms": 800, "debounce_ms": 250,
                            "departure_delay_ms": 3000, "cooldown_s": 30,
                            "auto": True}
        self._thread = None
        self._stop = threading.Event()
        self._activation_handler = None    # runtime wakes state machine
        # Subsystem→director ingest — the ONLY inbound entry for
        # producer threads that may hold their own locks (audio pump,
        # media drain, GIE capture, speech worker). A synchronous
        # handle_event on such a thread deadlocks against dispatch's
        # outbound calls (director._lock → subsystem._lock). Events
        # drain FIFO on a dedicated thread, one handle_event at a
        # time — dedup, stale-exec guards and ordering are unchanged.
        self._inbox = queue.Queue()
        self._inbox_thread = None
        self._ingest_lock = threading.Lock()
        self._last_tick = 0.0              # pump-progress heartbeat
                                           # (health stall detection)

    # ------------------------------------------------------------- logging
    def _log(self, etype, message, severity="info", data=None, corr=None):
        payload = dict(data or {})
        if self._exec:
            payload.setdefault("exec_id", self._exec["id"])
            payload.setdefault("scene_id", self._exec.get("scene_id"))
        self.events.log(etype, message, severity=severity,
                        source="director", device_id=self.device_id,
                        correlation_id=corr or
                        (self._exec["corr"] if self._exec else None),
                        data=payload)

    # ------------------------------------------------------------- deploy
    def deploy(self, definition):
        """Register a published definition (structural validation only —
        Studio publishes after full reference validation)."""
        errs = validate_definition(definition)["errors"]
        exp_id = (definition.get("experience") or {}).get("id")
        if errs:
            raise DirectorError("invalid_definition",
                                "; ".join(errs[:5]))
        if self._exec and self._exec["exp_id"] == exp_id:
            raise DirectorError("active_experience",
                                "cannot redeploy active experience")
        self._defs[exp_id] = definition
        self._defs_hash[exp_id] = definition_hash(definition)
        exp = definition.get("experience") or {}
        groups = exp.get("audio_groups") or {}
        audio = self.subsystems.get("audio")
        if groups and hasattr(audio, "register_groups"):
            audio.register_groups(groups)
        if exp.get("audio_ducking") and getattr(audio, "engine", None):
            audio.engine.set_ducking(exp["audio_ducking"], persist=False)
        cfg = exp.get("activation") or {}
        self._sensor_cfg.update({k: v for k, v in cfg.items()
                                 if k in self._sensor_cfg})
        self._log("experience_requested",
                  f"definition deployed: {exp_id} "
                  f"v{definition.get('experience', {}).get('version')}")
        return {"deployed": exp_id}

    def deployed(self):
        return {eid: {"version": d["experience"].get("version"),
                      "name": d["experience"].get("name"),
                      "auto": (d["experience"].get("activation") or {})
                              .get("auto", True)}
                for eid, d in self._defs.items()}

    # ------------------------------------------------------------- events
    def enqueue_event(self, evt):
        """Non-blocking inbound entry for SUBSYSTEM producer threads.
        The event is queued and processed by _ingest_loop on its own
        thread — the producer never waits on _lock, so a subsystem
        holding its own lock can never deadlock against our outbound
        dispatch. Returns a receipt, not the routing result."""
        if not self._auto_thread:
            return self.handle_event(evt)   # injected-clock tests: sync
        self._inbox.put_nowait(evt)
        self._ensure_ingest()
        return {"handled": None, "queued": True}

    def _ensure_ingest(self):
        with self._ingest_lock:
            if self._inbox_thread and self._inbox_thread.is_alive():
                return
            self._inbox_thread = threading.Thread(
                target=self._ingest_loop, daemon=True,
                name="director-ingest")
            self._inbox_thread.start()

    def _ingest_loop(self):
        while not self._stop.is_set():
            try:
                evt = self._inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.handle_event(evt)
            except Exception as e:
                self._log("experience_faulted",
                          f"inbound event error: {e}", severity="error")

    def handle_event(self, evt):
        """Normalize + route an inbound event. evt: {type, source, data,
        id?, correlation_id?}. Duplicate ids are dropped; events tagged
        with a stale exec/gen are ignored."""
        etype = evt.get("type")
        if not etype:
            return {"handled": False, "reason": "no type"}
        eid = evt.get("id")
        with self._lock:
            if eid and eid in self._seen_set:
                if self._exec:
                    self._log("event_rejected",
                              f"duplicate event dropped: {etype}",
                              severity="debug",
                              data={"event_type": etype,
                                    "reason": "duplicate",
                                    "event_source": evt.get("source")})
                return {"handled": False, "reason": "duplicate"}
            if eid:
                self._seen_events.append(eid)
                self._seen_set.add(eid)
                if len(self._seen_events) > 256:
                    self._seen_set.discard(self._seen_events.pop(0))
            # stale-execution guard
            d = evt.get("data") or {}
            if self._exec and d.get("exec_id") and \
                    d["exec_id"] != self._exec["id"]:
                self._log("event_rejected",
                          f"stale-exec event dropped: {etype}",
                          severity="debug",
                          data={"event_type": etype,
                                "reason": "stale exec",
                                "event_source": evt.get("source"),
                                "event_exec_id": d.get("exec_id")})
                return {"handled": False, "reason": "stale exec"}

            self._update_presence(etype, d)
            self._route_system(etype, evt)
            if self._exec:
                self._fire_event_triggers(etype, d)
                self._check_event_completion(etype, d)
                self._check_event_transitions(etype, d)
            self._maybe_auto_activate()
        return {"handled": True, "presence": self._presence["state"]}

    def _mark_present(self):
        """Candidate -> present; presence_confirmed behaves like a real
        inbound event (fires triggers, completions and transitions)."""
        p = self._presence
        p["state"] = PRESENCE_PRESENT
        p["since"] = self.now()
        p["present_ms"] = 0.0
        self._log("presence_confirmed", "visitor presence confirmed")
        if self._exec:
            self._fire_event_triggers("presence_confirmed", {})
            self._check_event_completion("presence_confirmed", {})
            self._check_event_transitions("presence_confirmed", {})
        self._maybe_auto_activate()

    def _update_presence(self, etype, data):
        p = self._presence
        cfg = self._sensor_cfg
        now = self.now()
        if etype in ("presence_detected", "motion_detected",
                     "visitor_approaching", "visitor_nearby"):
            if now - p["last_hit"] >= cfg["debounce_ms"] / 1000.0:
                if p["state"] in (PRESENCE_ABSENT, PRESENCE_DEPARTING):
                    p["state"] = PRESENCE_CANDIDATE
                    p["since"] = now
                p["last_hit"] = now
            if p["state"] == PRESENCE_CANDIDATE and \
                    now - p["since"] >= cfg["confirm_ms"] / 1000.0:
                self._mark_present()
        elif etype in ("presence_lost", "visitor_departing"):
            if p["state"] == PRESENCE_PRESENT:
                p["state"] = PRESENCE_DEPARTING
                p["since"] = now
        elif etype == "proximity":
            p["proximity"] = data.get("value") if isinstance(
                data.get("value"), (int, float)) else data.get("distance_mm")

    def _route_system(self, etype, evt):
        if etype == "manual_override":
            self._manual_hold = True
            self._log("manual_override",
                      "manual override — automated dispatch suspended",
                      severity="warning")
        elif etype == "manual_release":
            self._manual_hold = False
        elif etype == "emergency_stop":
            self.emergency_stop(str((evt.get("data") or {}).get("reason",
                                                               "e-stop")))
        elif etype == "experience_requested":
            d = evt.get("data") or {}
            if not self._exec:
                try:
                    self.start(d.get("experience_id"),
                               scene_id=d.get("scene_id"),
                               trigger={"kind": "event",
                                        "source": "experience_requested"})
                except DirectorError as e:
                    self._log("experience_faulted",
                              f"request rejected: {e}", severity="error")

    def _maybe_auto_activate(self):
        if self._exec or self._manual_hold or self._maintenance_block:
            return
        if self._presence["state"] != PRESENCE_PRESENT:
            return
        if self.now() < self._cooldown_until:
            return
        for d in self._defs.values():
            act = (d["experience"].get("activation") or {})
            if act.get("auto", True) and \
                    act.get("trigger", "presence_confirmed") == \
                    "presence_confirmed":
                try:
                    self.start(d["experience"]["id"], auto=True,
                               trigger={"kind": "auto",
                                        "source": "presence_confirmed"})
                except DirectorError as e:
                    self._log("experience_faulted",
                              f"auto-activation failed: {e}",
                              severity="error")
                return

    _maintenance_block = False
    _shutdown_block = False

    def set_maintenance(self, on):
        self._maintenance_block = bool(on)
        if on and self._exec:
            self.abort("maintenance mode entered")

    def set_shutdown_block(self, on):
        """System power-off pending — new starts are refused so nothing
        launches while the mirror tears down."""
        self._shutdown_block = bool(on)

    # ------------------------------------------------------------- execution
    def start(self, exp_id=None, scene_id=None, auto=False,
              trigger=None):
        with self._lock:
            if self._exec:
                raise DirectorError("busy", "experience already active")
            if self._shutdown_block:
                raise DirectorError("shutdown_pending",
                                    "system shutdown in progress")
            if self._maintenance_block:
                raise DirectorError("maintenance", "maintenance mode active")
            d = self._defs.get(exp_id) if exp_id else None
            if not d:
                autos = [x for x in self._defs.values()
                         if (x["experience"].get("activation") or {})
                         .get("auto", True)]
                d = autos[0] if len(autos) == 1 else None
            if not d:
                raise DirectorError("not_found", "no such/eligible "
                                                 "experience deployed")
            exp = d["experience"]
            # required capability gate
            missing = [c for c in exp.get("capabilities_required") or []
                       if not self._has_cap(c)]
            if missing:
                raise DirectorError(
                    "missing_capability",
                    f"required capabilities unavailable: {missing}")
            entry = scene_id or exp.get("entry_scene") or \
                d["scenes"][0]["id"]
            if entry not in {s["id"] for s in d["scenes"]}:
                raise DirectorError("not_found", f"scene '{entry}' missing")
            self._exec = {
                "id": uuid.uuid4().hex[:12],
                "exp_id": exp["id"], "version": exp.get("version"),
                "corr": uuid.uuid4().hex[:12],
                "def": d, "started": self.now(),
                "scene_id": None, "scene_started": 0.0,
                "cues": {}, "completed": set(),
                "vars": dict(exp.get("vars") or {}),
                "resources": {}, "gen": 0,
                "rand": random.Random(
                    self._seed if self._seed is not None else exp["id"]),
                "stage": "dormant", "auto": auto,
                "events_seen": 0, "warnings": [], "fault": None,
            }
            self._log("experience_started",
                      f"{exp.get('name', exp['id'])} v{exp.get('version')} "
                      f"started{' (auto)' if auto else ''}",
                      data={"exp_id": exp["id"],
                            "exp_name": exp.get("name"),
                            "version": exp.get("version"),
                            "definition_hash":
                                self._defs_hash.get(exp["id"]),
                            "auto": auto,
                            "trigger": trigger or {
                                "kind": "auto" if auto else "api",
                                "source": "director"}})
            exec_id = self._exec["id"]
            self._enter_scene(entry)
            self._ensure_thread()
            res = {"exec_id": exec_id, "exp_id": exp["id"],
                   "scene_id": entry}
            if self._exec is None:
                res["outcome"] = "ended_immediately"
            return res

    def _has_cap(self, cap):
        sub = self.subsystems.get(cap) or self.subsystems.get(
            cap.split(":")[0])
        return bool(sub and sub.available())

    def _enter_scene(self, scene_id):
        ex = self._exec
        if not ex:
            return                          # exec ended under nested pump
        scene = next(s for s in ex["def"]["scenes"] if s["id"] == scene_id)
        prev = ex["scene_id"]
        if prev:
            self._exit_scene()
        ex["scene_id"] = scene_id
        ex["scene_started"] = self.now()
        ex["gen"] += 1
        if scene.get("stage") in EXPERIENCE_STAGES:
            ex["stage"] = scene["stage"]
        for c in scene.get("cues", []):
            cd = cue_defaults(c)
            ex["cues"][cd["id"]] = {
                "def": cd, "status": CUE_PENDING, "due": None,
                "attempts": 0, "resource": cue_resource(cd),
                "corr": f"{ex['corr']}:{cd['id']}"}
        self._log("scene_entered", f"scene {scene_id} "
                  f"(stage {ex['stage']})",
                  data={"from": prev, "stage": ex["stage"],
                        "gen": ex["gen"],
                        "expected_duration_s": scene.get("timeout_s")})
        self._schedule_scene(scene)
        self._pump()

    def _exit_scene(self):
        ex = self._exec
        scene = next((s for s in ex["def"]["scenes"]
                      if s["id"] == ex["scene_id"]), None)
        # scene-exit cues run synchronously before teardown
        if scene:
            for c in scene.get("cues", []):
                if (c.get("trigger") or {}).get("type") == "scene_exit":
                    cd = cue_defaults(c)
                    self._log("cue_started", f"exit cue {cd['id']}",
                              data={"cue_id": cd["id"],
                                    "trigger": "scene_exit"})
                    sub = self._sub_for(cd)
                    if sub and sub.available():
                        try:
                            sub.execute(cd, self._cond_ctx())
                        except Exception:
                            pass
        for cs in list(ex["cues"].values()):
            if cs["status"] in (CUE_PENDING, CUE_SCHED, CUE_DISP):
                self._cancel_cue(cs, "scene exit")
        ex["cues"] = {}
        ex["resources"] = {}               # scene-owned resources released
        self._log("scene_completed",
                  f"scene {ex['scene_id']} completed",
                  data={"scene_id": ex["scene_id"],
                        "duration_s": round(
                            self.now() - ex["scene_started"], 3),
                        "outcome": "completed"})

    def _cancel_cue(self, cs, why):
        if cs["status"] == CUE_DISP:
            sub = self._sub_for(cs["def"])
            if sub:
                try:
                    sub.cancel(cs["def"])
                except Exception:
                    pass
        cs["status"] = CUE_CANCELLED
        res = cs["resource"]
        if res and self._exec["resources"].get(res) == cs["def"]["id"]:
            del self._exec["resources"][res]
        self._log("cue_completed", f"cue {cs['def']['id']} cancelled ({why})",
                  data={"cue_id": cs["def"]["id"], "status": CUE_CANCELLED,
                        "reason": why, "cancelled": True},
                  corr=cs.get("corr"))

    def _schedule_scene(self, scene):
        ex = self._exec
        now = self.now()
        for cid, cs in ex["cues"].items():
            t = cs["def"]["trigger"]
            tt = t.get("type", "immediate")
            if tt == "immediate":
                cs["due"] = now
                cs["status"] = CUE_SCHED
            elif tt == "offset_ms":
                cs["due"] = now + t["offset_ms"] / 1000.0
                cs["status"] = CUE_SCHED
            # on_cue/on_event/on_condition/scene_exit/manual/timeout arm
            # lazily via their trigger paths.

    # ------------------------------------------------------------- pump/tick
    def _pump(self):
        """Dispatch whatever is dispatchable right now; evaluate scene
        completion and transitions. Called from tick(), event handling and
        scene entry — never blocks."""
        ex = self._exec
        if not ex:
            return
        scene = next((s for s in ex["def"]["scenes"]
                      if s["id"] == ex["scene_id"]), None)
        if not scene:
            return self._fault("scene_def_lost")
        now = self.now()

        # cue timeouts + adapter-tracked completion
        for cs in list(ex["cues"].values()):
            if cs["status"] == CUE_DISP:
                cd = cs["def"]
                if cd.get("timeout_ms") and now - cs["dispatched_at"] > \
                        cd["timeout_ms"] / 1000.0:
                    self._fail_cue(cs, "timeout")
                    continue
                if cd["completion"].get("type") == "adapter":
                    sub = self._sub_for(cd)
                    done = sub.is_done(cd) if sub else None
                    if done:
                        self._complete_cue(cs)
                elif "completion_wanted" in cs:
                    if cs["completion_wanted"] <= ex["completed"]:
                        self._complete_cue(cs)
                elif cd["completion"].get("type") == "duration_ms" and \
                        now - cs["dispatched_at"] >= \
                        cd["completion"]["duration_ms"] / 1000.0:
                    self._complete_cue(cs)

        # fire due triggers
        for cs in list(ex["cues"].values()):
            cd = cs["def"]
            t = cd["trigger"]
            tt = t.get("type", "immediate")
            if cs["status"] == CUE_SCHED and cs["due"] is not None and \
                    now >= cs["due"]:
                self._dispatch(cs)
            elif cs["status"] == CUE_PENDING and tt == "on_condition" and \
                    eval_condition(t.get("condition") or {},
                                   self._cond_ctx()):
                self._dispatch(cs)
            elif cs["status"] == CUE_PENDING and tt == "timeout" and \
                    now - ex["scene_started"] >= \
                    (scene.get("timeout_s", 0) * 1) and \
                    scene.get("timeout_s"):
                self._dispatch(cs)
            # dependency-gated immediate cues
            elif cs["status"] == CUE_PENDING and tt == "on_cue" and \
                    t.get("cue") in ex["completed"]:
                self._dispatch(cs)

        # resource-blocked scheduled cues retry
        for cs in list(ex["cues"].values()):
            if cs["status"] == CUE_SCHED and cs.get("retry_at") and \
                    now >= cs["retry_at"]:
                self._dispatch(cs)

        # scene completion / transitions
        self._eval_transitions(scene)

    def tick(self):
        with self._lock:
            # presence timing maintenance — runs even while idle (it is
            # what drives auto-activation)
            p = self._presence
            if p["state"] == PRESENCE_CANDIDATE and \
                    (self.now() - p["since"]) * 1000.0 >= \
                    self._sensor_cfg["confirm_ms"]:
                self._mark_present()
            if p["state"] == PRESENCE_PRESENT:
                p["present_ms"] = (self.now() - p["since"]) * 1000.0
            elif p["state"] == PRESENCE_DEPARTING and \
                    (self.now() - p["since"]) * 1000.0 > \
                    self._sensor_cfg["departure_delay_ms"]:
                p["state"] = PRESENCE_ABSENT
                self._log("presence_lost", "visitor departed")
            ex = self._exec
            if not ex:
                return
            # max experience duration
            exp = ex["def"]["experience"]
            if exp.get("max_duration_s") and \
                    self.now() - ex["started"] > exp["max_duration_s"]:
                self._log("experience_aborted",
                          "max duration exceeded", severity="warning")
                return self._finish("aborted")
            scene = next((s for s in ex["def"]["scenes"]
                          if s["id"] == ex["scene_id"]), None)
            if scene and scene.get("timeout_s") and \
                    self.now() - ex["scene_started"] > scene["timeout_s"]:
                self._scene_timeout(scene)
                return
            self._pump()

    def _scene_timeout(self, scene):
        behavior = scene.get("timeout_behavior", "abort")
        self._log("scene_completed",
                  f"scene {scene['id']} timeout -> {behavior}",
                  severity="warning",
                  data={"scene_id": scene["id"],
                        "duration_s": round(
                            self.now() - self._exec["scene_started"], 3),
                        "outcome": "timeout",
                        "timeout_behavior": behavior})
        if behavior == "departure":
            self._goto_stage_scene("departure") or self._finish("aborted")
        elif behavior.startswith("scene:"):
            self._enter_scene(behavior.split(":", 1)[1])
        elif behavior == "next":
            nxt = scene.get("next")
            self._enter_scene(nxt) if nxt else self._finish("completed")
        else:
            self.abort(f"scene {scene['id']} timeout")

    def _goto_stage_scene(self, stage):
        for s in self._exec["def"]["scenes"]:
            if s.get("stage") == stage:
                self._enter_scene(s["id"])
                return True
        return False

    def _eval_transitions(self, scene):
        ex = self._exec
        if not ex:                      # nested pump may have finished us
            return
        if scene.get("completion") == "all_cues_done" or \
                scene.get("completion") is None:
            live = [cs for cs in ex["cues"].values()
                    if cs["status"] in (CUE_PENDING, CUE_SCHED, CUE_DISP)]
            required_failed = [cs for cs in ex["cues"].values()
                               if cs["status"] == CUE_FAILED and
                               cs["def"].get("required")]
            if required_failed:
                pol = required_failed[0]["def"].get("on_failure")
                if pol == "abort":
                    return self.abort("required cue failed")
                if pol == "skip_scene":
                    nxt = scene.get("next")
                    return self._enter_scene(nxt) if nxt else \
                        self._finish("completed")
            if not live:
                # all cues terminal — scene may complete
                for tr in scene.get("transitions", []):
                    if tr.get("when") == "all_cues_done" or (
                            "condition" in tr and
                            eval_condition(tr["condition"],
                                           self._cond_ctx())) or (
                            "condition" not in tr and "event" not in tr
                            and tr.get("when") != "all_cues_done"):
                        return self._enter_scene(tr["to_scene"])
                nxt = scene.get("next")
                if nxt:
                    return self._enter_scene(nxt)
                if scene.get("completion") == "all_cues_done" or \
                        scene.get("terminal"):
                    return self._finish("completed")
        # condition transitions (evaluated whenever pump runs)
        for tr in scene.get("transitions", []):
            if "condition" in tr and \
                    eval_condition(tr["condition"], self._cond_ctx()):
                self._log("scene_transition",
                          f"{scene['id']} -> {tr['to_scene']} "
                          f"(condition)",
                          data={"scene_id": scene["id"],
                                "to_scene": tr["to_scene"],
                                "via": "condition",
                                "condition": tr.get("condition")})
                return self._enter_scene(tr["to_scene"])

    def _check_event_transitions(self, etype, data):
        ex = self._exec
        if not ex:
            return
        scene = next((s for s in ex["def"]["scenes"]
                      if s["id"] == ex["scene_id"]), None)
        if not scene:
            return
        # decision trace — which transitions applied to this inbound
        # event, what their conditions evaluated to, and what was
        # selected. Emitted for EVERY routed event while an exec is
        # active: an event with zero candidates is itself the key
        # diagnostic (e.g. a response category nobody listens for).
        cands = []
        selected = None
        for tr in scene.get("transitions", []):
            if tr.get("event") != etype:
                continue
            cond = tr.get("condition")
            ok = True if cond is None else bool(
                eval_condition(cond, self._cond_ctx()))
            cand = {"to_scene": tr.get("to_scene"), "event": etype,
                    "condition": cond, "condition_met": ok,
                    "selected": False}
            if ok and selected is None:
                selected = tr
                cand["selected"] = True
            cands.append(cand)
        ctx = self._cond_ctx()
        self._log("transition_evaluated",
                  f"event {etype}: {len(cands)} candidate(s)"
                  f"{'' if selected else ' — no transition'}",
                  severity="debug",
                  data={"event": etype,
                        "event_source": data.get("source")
                        or data.get("source_subsystem"),
                        "scene_id": scene["id"],
                        "candidates": cands,
                        "selected": selected["to_scene"] if selected
                        else None,
                        "context": {"presence": ctx.get("presence"),
                                    "interaction_state":
                                        ctx.get("interaction_state"),
                                    "interaction_result":
                                        ctx.get("interaction_result"),
                                    "vars": {k: v for k, v in
                                             (ctx.get("vars") or {})
                                             .items()}},
                        "director_state": ex["stage"]})
        if selected is not None:
            self._log("scene_transition",
                      f"{scene['id']} -> {selected['to_scene']} "
                      f"(event {etype})",
                      data={"scene_id": scene["id"],
                            "to_scene": selected["to_scene"],
                            "via": "event", "event": etype})
            return self._enter_scene(selected["to_scene"])

    def _fire_event_triggers(self, etype, data):
        ex = self._exec
        if not ex:
            return
        scene_at_entry = ex["scene_id"]
        for cs in list(ex["cues"].values()):
            if self._exec is not ex or ex["scene_id"] != scene_at_entry:
                return                  # dispatch side-effect changed scene
            if cs["status"] != CUE_PENDING:
                continue
            t = cs["def"]["trigger"]
            if t.get("type") == "on_event" and t.get("event") == etype:
                cond = t.get("condition")
                if cond and not eval_condition(cond, self._cond_ctx()):
                    continue
                self._dispatch(cs)

    def _check_event_completion(self, etype, data):
        ex = self._exec
        if not ex:
            return
        scene_at_entry = ex["scene_id"]
        for cs in list(ex["cues"].values()):
            if self._exec is not ex or ex["scene_id"] != scene_at_entry:
                return                  # a completion re-entered scenes
            if cs["status"] != CUE_DISP:
                continue
            comp = cs["def"]["completion"]
            if comp.get("type") == "event" and comp.get("event") == etype:
                gen = data.get("exec_gen") or data.get("gen")
                if gen is not None and int(gen) != ex["gen"]:
                    continue              # stale generation ack
                self._complete_cue(cs)

    # ------------------------------------------------------------- dispatch
    def _sub_for(self, cd):
        sub_name = cd.get("subsystem") or cue_type(cd).split(".", 1)[0]
        if sub_name == "control":
            return None
        return self.subsystems.get(sub_name)

    def _dispatch(self, cs):
        ex = self._exec
        cd = cs["def"]
        if self._manual_hold and cs["def"]["trigger"].get("type") != \
                "manual":
            cs["status"] = CUE_SCHED
            cs["due"] = self.now() + 0.5    # recheck after override clears
            return
        # resource acquisition
        res = cs["resource"]
        if res:
            owner = ex["resources"].get(res)
            if owner and owner != cd["id"]:
                if cd.get("conflict") == "preempt":
                    victim = ex["cues"].get(owner)
                    if victim:
                        self._cancel_cue(victim, f"preempted by {cd['id']}")
                elif cd.get("shared"):
                    pass
                else:
                    cs["retry_at"] = self.now() + 0.25
                    cs["status"] = CUE_SCHED
                    self._log("cue_started",
                              f"cue {cd['id']} waiting on {res}",
                              severity="debug",
                              data={"cue_id": cd["id"], "conflict": res},
                              corr=cs.get("corr"))
                    return
            ex["resources"][res] = cd["id"]
        if cd.get("condition") and not eval_condition(
                cd["condition"], self._cond_ctx()):
            cs["status"] = CUE_SKIPPED
            self._log("cue_completed", f"cue {cd['id']} skipped "
                      f"(condition false)",
                      data={"cue_id": cd["id"], "status": CUE_SKIPPED,
                            "reason": "condition false"},
                      corr=cs.get("corr"))
            if res and ex["resources"].get(res) == cd["id"]:
                del ex["resources"][res]
            return
        self._run_cue(cs)

    def _run_cue(self, cs):
        cd = cs["def"]
        cs["attempts"] += 1
        t = cue_type(cd)
        due = cs.get("due")
        self._log("cue_started", f"cue {cd['id']}: {t}",
                  data={"cue_id": cd["id"], "cue": t,
                        "attempt": cs["attempts"],
                        "subsystem": cd.get("subsystem"),
                        "completion": cd["completion"].get("type", "ack"),
                        "resource": cs["resource"],
                        "trigger": (cd.get("trigger") or {}).get("type"),
                        "eligible_at_ms": round(due * 1000)
                        if due is not None else None,
                        "dispatch_lag_ms": round(
                            (self.now() - due) * 1000)
                        if due is not None else None},
                  corr=cs["corr"])
        if t.startswith("control."):
            return self._run_control(cs)
        sub = self._sub_for(cd)
        if not sub or not sub.available():
            return self._fail_cue(cs, "subsystem unavailable")
        try:
            ack, info = sub.execute(cd, self._cond_ctx())
        except Exception as e:
            return self._fail_cue(cs, f"dispatch error: {e}")
        # acknowledgement != execution — recorded separately so the
        # report can distinguish dispatch ack from observed completion
        self._log("cue_dispatched",
                  f"cue {cd['id']} {'ack' if ack else 'nack'}: {info}",
                  severity="debug" if ack else "warning",
                  data={"cue_id": cd["id"], "ack": bool(ack),
                        "info": info},
                  corr=cs["corr"])
        if not ack:
            retry = cd.get("retry") or {}
            if cs["attempts"] <= retry.get("count", 0):
                cs["status"] = CUE_SCHED
                cs["retry_at"] = self.now() + retry.get("delay_ms", 500) \
                    / 1000.0
                return
            return self._fail_cue(cs, f"not acknowledged: {info}")
        cs["status"] = CUE_DISP
        cs["dispatched_at"] = self.now()
        comp = cd["completion"].get("type", "ack")
        if comp == "ack":
            self._complete_cue(cs)

    def _run_control(self, cs):
        ex = self._exec
        cd = cs["def"]
        t = cue_type(cd)
        p = cd["params"]
        cs["status"] = CUE_DISP
        cs["dispatched_at"] = self.now()
        if t == "control.wait_cues":
            cs["completion_wanted"] = set(p.get("cues") or [])
            return                            # completes via tick check below
        if t == "control.wait_event":
            cd["completion"] = {"type": "event", "event": p.get("event")}
            return                            # completes via _check_event_completion
        if t in ("control.branch", "control.random", "control.transition"):
            # scene-jumping cues complete WITHOUT pumping first — an
            # all_cues_done evaluation must not finish the experience
            # out from under an explicit jump.
            cs["status"] = CUE_DONE
            res = cs["resource"]
            if res and ex["resources"].get(res) == cd["id"]:
                del ex["resources"][res]
            ex["completed"].add(cd["id"])
            self._log("cue_completed", f"cue {cd['id']} completed",
                      data={"cue_id": cd["id"], "status": "completed",
                            "via": cue_type(cd)},
                      corr=cs.get("corr"))
            if t == "control.transition":
                return self._enter_scene(p["to_scene"])
            if t == "control.branch":
                key = "then" if eval_condition(
                    p.get("condition") or {}, self._cond_ctx()) else "else"
                target = (p.get(key) or {}).get("to_scene")
                if target:
                    return self._enter_scene(target)
                return self._pump()
            opts = p.get("options") or []
            pick = ex["rand"].choice(opts) if opts else None
            target = pick["to_scene"] if isinstance(pick, dict) else pick
            if target:
                return self._enter_scene(target)
            return self._pump()
        if t == "control.complete":
            self._complete_cue(cs)
            return self._finish("completed")
        self._complete_cue(cs)

    def _complete_cue(self, cs):
        ex = self._exec
        if cs["status"] in TERMINAL_CUE:
            return
        cs["status"] = CUE_DONE
        res = cs["resource"]
        if res and ex["resources"].get(res) == cs["def"]["id"]:
            del ex["resources"][res]        # release for the next owner
        ex["completed"].add(cs["def"]["id"])
        self._log("cue_completed", f"cue {cs['def']['id']} completed",
                  data={"cue_id": cs["def"]["id"], "status": "completed",
                        "completion":
                            cs["def"]["completion"].get("type", "ack"),
                        "exec_ms": round((self.now() - cs.get(
                            "dispatched_at", self.now())) * 1000)
                        if cs.get("dispatched_at") else None},
                  corr=cs.get("corr"))
        self._pump()                       # completion-driven execution

    def _fail_cue(self, cs, why):
        cs["status"] = CUE_FAILED
        sub = self._sub_for(cs["def"])
        if sub:                          # release cue-held resources
            try:                         # (duck holds etc.) — a failed
                sub.cancel(cs["def"])    # cue must not leak mixer state
            except Exception:
                pass
        res = cs["resource"]
        if res and self._exec["resources"].get(res) == cs["def"]["id"]:
            del self._exec["resources"][res]
        required = cs["def"].get("required")
        self._log("cue_failed", f"cue {cs['def']['id']} failed: {why}",
                  severity="error" if required else "warning",
                  data={"cue_id": cs["def"]["id"], "required": required,
                        "reason": why,
                        "attempts": cs["attempts"]},
                  corr=cs.get("corr"))
        if cs["def"].get("on_failure") == "abort" or \
                (required and cs["def"].get("on_failure") != "continue"):
            pass                           # handled at scene eval
        self._pump()

    def _cond_ctx(self):
        ex = self._exec or {}
        p = self._presence
        ctx = {
            "_exec_id": ex.get("id"), "_corr": ex.get("corr"),
            "presence": p["state"], "presence_ms": p["present_ms"],
            "proximity": p["proximity"],
            "scene_elapsed_ms":
                (self.now() - ex.get("scene_started", 0)) * 1000.0
                if ex else 0,
            "elapsed_ms": (self.now() - ex.get("started", 0)) * 1000.0
            if ex else 0,
            "active_cues": sum(1 for cs in (ex.get("cues") or {}).values()
                               if cs["status"] == CUE_DISP),
            "completed_cues": ex.get("completed", set()),
            "vars": ex.get("vars", {}),
            "rand": (ex.get("rand").random if ex.get("rand")
                     else random.random),
        }
        # subsystem-contributed fields (e.g. interaction_state/result)
        for sub in (self.subsystems or {}).values():
            f = getattr(sub, "cond_ctx", None)
            if f:
                try:
                    ctx.update(f() or {})
                except Exception:
                    pass
        return ctx

    # ------------------------------------------------------------- endings
    def abort(self, reason="aborted"):
        with self._lock:
            if not self._exec:
                return {"aborted": False}
            self._log("experience_aborted", f"abort: {reason}",
                      severity="warning")
            return self._finish("aborted", reason)

    def depart(self):
        """Graceful departure — jump to departure scene, else abort."""
        with self._lock:
            if not self._exec:
                return {"departed": False}
            if not self._goto_stage_scene("departure"):
                return self._finish("completed", "departure requested")
            return {"departed": True}

    def emergency_stop(self, reason="emergency stop"):
        with self._lock:
            self._log("emergency_stop", f"E-STOP: {reason}",
                      severity="critical")
            self._safe_state_all()
            if self._exec:
                return self._finish("aborted", f"e-stop: {reason}")
            return {"estop": True}

    def _fault(self, why):
        self._log("experience_faulted", f"fault: {why}", severity="error")
        self._safe_state_all()
        return self._finish("faulted", why)

    def _finish(self, outcome, reason=""):
        ex = self._exec
        if not ex or getattr(self, "_finishing", False):
            return None                    # reentry via safe_state callbacks
        self._finishing = True
        ex["gen"] += 1                      # invalidate stale acks
        for cs in ex["cues"].values():
            if cs["status"] in (CUE_PENDING, CUE_SCHED, CUE_DISP):
                self._cancel_cue(cs, f"experience {outcome}")
        if outcome in ("completed", "aborted", "faulted"):
            self._safe_state_all()
        if ex.get("scene_id") is not None:
            # close the open scene honestly — the recorder can then
            # reconcile the final scene as terminated-with-experience
            # instead of 'open_at_termination' on a clean completion
            self._log("scene_completed",
                      f"scene {ex['scene_id']} ended with experience "
                      f"({outcome})",
                      data={"scene_id": ex["scene_id"],
                            "duration_s": round(
                                self.now() - ex["scene_started"], 3),
                            "outcome": outcome,
                            "reason": "experience terminated"})
        cd_s = self._sensor_cfg["cooldown_s"]
        self._cooldown_until = self.now() + cd_s
        evt = {"completed": "experience_completed",
               "aborted": "experience_aborted",
               "faulted": "experience_faulted"}[outcome]
        self._log(evt, f"{ex['exp_id']} {outcome}: {reason}",
                  severity="warning" if outcome != "completed" else "info",
                  data={"outcome": outcome, "reason": reason,
                        "duration_ms": round(
                            (self.now() - ex["started"]) * 1000)})
        result = {"outcome": outcome, "exec_id": ex["id"],
                  "exp_id": ex["exp_id"], "reason": reason}
        self._exec = None
        self._finishing = False
        return result

    def _safe_state_all(self):
        for sub in self.subsystems.values():
            try:
                sub.safe_state()
            except Exception:
                pass

    # ------------------------------------------------------------- thread
    def _ensure_thread(self):
        if not self._auto_thread or \
                (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="experience-director")
        self._thread.start()

    def _loop(self):
        while not self._stop.wait(0.1):
            try:
                self._last_tick = time.monotonic()
                self.tick()
            except Exception as e:
                self._log("experience_faulted", f"tick error: {e}",
                          severity="error")
            if not self._exec:
                if self._presence["state"] != PRESENCE_ABSENT:
                    continue               # stay armed for auto-activation
                return                     # exit thread when fully idle

    def shutdown(self):
        if self._exec:
            self.abort("runtime shutdown")
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self._inbox_thread:
            self._inbox_thread.join(timeout=2)

    # ------------------------------------------------------------- monitor
    def snapshot(self, wait_s=0.75):
        """Execution monitor — must stay responsive even while _pump holds
        the lock inside subsystem calls (media commands can block on
        libvlc for bounded periods). Subsystem availability is probed
        OUTSIDE the lock (it may do I/O); the exec-state read uses a
        bounded acquire and degrades to a busy snapshot rather than
        hanging the HTTP request — the v0.6.7 freeze showed
        snapshot() behind a deadlocked lock kills the monitor."""
        subs = {n: {"simulated": s.simulated,
                    "available": s.available()}
                for n, s in self.subsystems.items()}
        if not self._lock.acquire(timeout=wait_s):
            return {"state": "busy",
                    "busy": True,
                    "presence": self._presence["state"],
                    "deployed": {eid: {"version": d["experience"]
                                       .get("version"),
                                       "name": d["experience"].get("name")}
                                 for eid, d in self._defs.items()},
                    "subsystems": subs}
        try:
            ex = self._exec
            base = {
                "state": "idle" if not ex else "running",
                "presence": self._presence["state"],
                "presence_ms": self._presence["present_ms"],
                "maintenance_block": self._maintenance_block,
                "manual_hold": self._manual_hold,
                "cooldown_s_remaining": max(
                    0.0, round(self._cooldown_until - self.now(), 1)),
                "deployed": self.deployed(),
                "subsystems": subs,
            }
            if not ex:
                return base
            cues = {}
            for cid, cs in ex["cues"].items():
                cues.setdefault(cs["status"], []).append(cid)
            base.update({
                "exec_id": ex["id"], "exp_id": ex["exp_id"],
                "version": ex["version"],
                "name": ex["def"]["experience"].get("name"),
                "stage": ex["stage"], "scene_id": ex["scene_id"],
                "elapsed_ms": round((self.now() - ex["started"]) * 1000),
                "scene_elapsed_ms": round(
                    (self.now() - ex["scene_started"]) * 1000),
                "cues": cues,
                "resources": dict(ex["resources"]),
                "auto": ex["auto"], "warnings": ex["warnings"][-10:],
            })
            return base
        finally:
            self._lock.release()
