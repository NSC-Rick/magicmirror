"""Experience contract — shared between Studio (authoring/validation)
and the Runtime Experience Director (execution).

Definitions are declarative JSON: Experience -> Scenes -> Cues +
Conditions/Transitions. No executable code in definitions; conditions
are validated operator structures evaluated by the Director.
"""

# ---------------------------------------------------------------- lifecycle
# Experience-level lifecycle (distinct from low-level runtime STATES).
EXPERIENCE_STAGES = [
    "dormant", "detection", "anticipation", "manifestation",
    "engagement", "departure", "recovery",
]
TERMINAL_STATES = ["completed", "aborted", "faulted"]

# ---------------------------------------------------------------- subsystems
SUBSYSTEMS = ["media", "lighting", "audio", "voice", "physical", "control"]

CUE_TYPES = {
    "media": ["black", "play", "play_loop", "play_category",
              "stop", "animation_state"],
    "lighting": ["effect", "zone", "transition", "set", "fade", "off"],
    "audio": ["play", "loop", "fade", "stop", "pause", "resume",
              "volume", "set_volume", "set_mute", "play_group",
              "apply_preset", "stop_all"],
    "voice": ["dialogue", "listen", "think", "speak"],
    "physical": ["effect", "stop", "reset"],
    "control": ["wait_event", "wait_cues", "branch", "random",
                "transition", "complete"],
}
ALL_CUE_TYPES = {f"{s}.{t}" for s, ts in CUE_TYPES.items() for t in ts}

# ---------------------------------------------------------------- triggers
TRIGGER_TYPES = [
    "immediate",       # fire on scene entry
    "offset_ms",       # fire at offset from scene entry (monotonic)
    "on_cue",          # fire when a named cue completes
    "on_event",        # fire when a named event type arrives
    "on_condition",    # fire when a condition becomes true
    "scene_exit",      # fire as the scene is leaving
    "manual",          # only via explicit operator action
    "timeout",         # fire at scene timeout
]

# ---------------------------------------------------------------- events
# Normalized event types flowing into the Director. Sources tag themselves;
# payload lives under evt["data"].
EVENT_TYPES = [
    # visitor
    "presence_detected", "presence_confirmed", "visitor_approaching",
    "visitor_nearby", "visitor_departing", "presence_lost",
    "motion_detected", "proximity",
    # media
    "playback_started", "playback_completed", "playback_interrupted",
    "playback_failed", "animation_state_changed",
    # lighting/physical
    "command_acknowledged", "effect_started", "effect_completed",
    "effect_failed", "controller_unavailable", "controller_recovered",
    # audio
    "audio_started", "audio_completed", "audio_failed", "audio_stopped",
    "audio_ducked", "audio_restored",
    # conversation
    "listening_started", "speech_detected", "speech_completed",
    "response_requested", "response_available", "speaking_completed",
    "conversation_timeout",
    # experience (emitted by the Director)
    "experience_requested", "experience_started", "scene_entered",
    "scene_completed", "cue_started", "cue_completed", "cue_failed",
    "scene_transition", "experience_completed", "experience_aborted",
    "experience_faulted",
    # system
    "manual_override", "maintenance_entered", "emergency_stop",
    "device_disconnected", "device_reconnected", "runtime_shutdown",
]

# ---------------------------------------------------------------- resources
# Cue type -> resource it exclusively owns while active. Cues sharing a
# resource cannot overlap unless the cue sets shared=True.
RESOURCE_BY_CUE = {
    "media.play": "display", "media.play_loop": "display",
    "media.play_category": "display", "media.black": "display",
    "media.stop": "display", "media.animation_state": "display",
    "voice.dialogue": "voice", "voice.listen": "voice",
    "voice.think": "voice", "voice.speak": "voice",
    "physical.effect": "physical", "physical.stop": "physical",
    "physical.reset": "physical",
}
# lighting.* cues own "lighting:<zone>" (params.zone, default "all").


def cue_type(cue):
    return cue.get("type") or f"{cue.get('subsystem')}.{cue.get('action')}"


def cue_resource(cue):
    t = cue_type(cue)
    p = cue.get("params") or {}
    if t.startswith("lighting."):
        return f"lighting:{p.get('zone', 'all')}"
    if t.startswith("audio."):
        if t in ("audio.stop_all", "audio.apply_preset"):
            return "audio:ctl"
        return f"audio:{p.get('bus') or 'sound_effects'}"
    return RESOURCE_BY_CUE.get(t)


# ---------------------------------------------------------------- conditions
# Declarative condition: {"field": ..., "op": ..., "value": ...}
# or {"all":[...]} / {"any":[...]} / {"not": {...}}
CONDITION_OPS = ["eq", "ne", "lt", "le", "gt", "ge", "in", "present",
                 "truthy", "falsy"]
CONDITION_FIELDS = [
    "presence",            # absent|present|departing (normalized visitor)
    "presence_ms",         # continuous presence duration
    "proximity",           # last proximity reading (numeric)
    "scene_elapsed_ms", "elapsed_ms", "active_cues",
    "cue_completed",       # value = cue name/id
    "var",                 # value = {"name":..., "equals":...}
    "random_pct",          # deterministic-seeded percentage
]


def eval_condition(cond, ctx):
    """Evaluate a declarative condition against the execution context.
    ctx provides: presence, presence_ms, proximity, scene_elapsed_ms,
    elapsed_ms, active_cues, completed_cues(set), vars(dict), rand()."""
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_condition(c, ctx) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, ctx) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], ctx)
    field, op, val = cond.get("field"), cond.get("op", "eq"), cond.get("value")
    if field == "var":
        name = (val or {}).get("name", "")
        cur = ctx.get("vars", {}).get(name)
        val = (val or {}).get("equals")
    elif field == "cue_completed":
        cur = val in ctx.get("completed_cues", set())
        return cur if op == "truthy" or op == "eq" else not cur
    elif field == "random_pct":
        cur = ctx.get("rand", lambda: 1.0)() * 100.0
    else:
        cur = ctx.get(field)
    if op == "present":
        return cur is not None
    if op == "truthy":
        return bool(cur)
    if op == "falsy":
        return not cur
    if op == "eq":
        return cur == val
    if op == "ne":
        return cur != val
    if op == "in":
        return cur in (val or [])
    try:
        if op == "lt":
            return cur is not None and cur < val
        if op == "le":
            return cur is not None and cur <= val
        if op == "gt":
            return cur is not None and cur > val
        if op == "ge":
            return cur is not None and cur >= val
    except TypeError:
        return False
    return False


# ---------------------------------------------------------------- validation
def validate_condition(cond, path, problems):
    if not isinstance(cond, dict):
        problems.append(f"{path}: condition must be an object")
        return
    for comb in ("all", "any"):
        if comb in cond:
            if not isinstance(cond[comb], list) or not cond[comb]:
                problems.append(f"{path}.{comb}: needs a non-empty list")
            for i, c in enumerate(cond.get(comb) or []):
                validate_condition(c, f"{path}.{comb}[{i}]", problems)
            return
    if "not" in cond:
        validate_condition(cond["not"], f"{path}.not", problems)
        return
    if cond.get("field") not in CONDITION_FIELDS:
        problems.append(f"{path}: unknown field '{cond.get('field')}'")
    if cond.get("op", "eq") not in CONDITION_OPS:
        problems.append(f"{path}: unknown op '{cond.get('op')}')")


def validate_definition(defn, resolve=None):
    """Validate a full experience definition.
    resolve: {"asset": fn(id)->bool, "effect": fn(name)->bool,
              "capability": fn(name)->bool} — Studio supplies lookups;
    runtime may pass None (structural checks only).
    Returns {"errors": [...], "warnings": [...]}."""
    resolve = resolve or {}
    errors, warnings = [], []
    if not isinstance(defn, dict):
        return {"errors": ["definition must be an object"], "warnings": []}
    exp = defn.get("experience") or {}
    scenes = defn.get("scenes") or []
    if not exp.get("id"):
        errors.append("experience.id required")
    scene_ids = [s.get("id") for s in scenes]
    if len(scene_ids) != len(set(scene_ids)):
        errors.append("duplicate scene ids")
    if not scenes:
        errors.append("at least one scene required")
        return {"errors": errors, "warnings": warnings}
    entry = exp.get("entry_scene") or scenes[0].get("id")
    if entry not in scene_ids:
        errors.append(f"entry_scene '{entry}' not found")

    # cue ids unique; deps/targets resolvable
    all_cues = {}
    for s in scenes:
        for c in s.get("cues", []):
            cid = c.get("id")
            if cid in all_cues:
                errors.append(f"duplicate cue id '{cid}'")
            all_cues[cid] = (s.get("id"), c)

    reach = {entry}
    changed = True
    while changed:  # reachability fixpoint
        changed = False
        for s in scenes:
            sid = s.get("id")
            if sid not in reach:
                continue
            nxts = {t.get("to_scene") for t in s.get("transitions", [])}
            nxts.add(s.get("next"))
            for c in s.get("cues", []):  # scene-jumping control cues count
                t, cp = cue_type(c), c.get("params") or {}
                if t == "control.transition":
                    nxts.add(cp.get("to_scene"))
                elif t == "control.branch":
                    nxts.add((cp.get("then") or {}).get("to_scene"))
                    nxts.add((cp.get("else") or {}).get("to_scene"))
                elif t == "control.random":
                    nxts.update(cp.get("options") or [])
            nxts.discard(None)
            for n in nxts:
                if n not in scene_ids:
                    errors.append(f"scene {sid}: transition to missing "
                                  f"scene '{n}'")
                elif n not in reach:
                    reach.add(n); changed = True
    for s in scenes:
        if s.get("id") not in reach:
            warnings.append(f"scene '{s.get('id')}' unreachable from entry")

    for s in scenes:
        sid = s.get("id")
        if s.get("stage") and s["stage"] not in EXPERIENCE_STAGES:
            errors.append(f"scene {sid}: unknown stage '{s['stage']}'")
        for i, cue in enumerate(s.get("cues", [])):
            cp = f"scene {sid} cue[{i}] '{cue.get('id')}'"
            t = cue_type(cue)
            if t not in ALL_CUE_TYPES:
                errors.append(f"{cp}: unknown type '{t}'")
                continue
            trig = cue.get("trigger", {"type": "immediate"})
            tt = trig.get("type", "immediate")
            if tt not in TRIGGER_TYPES:
                errors.append(f"{cp}: unknown trigger '{tt}'")
            if tt == "offset_ms" and not isinstance(
                    trig.get("offset_ms"), (int, float)):
                errors.append(f"{cp}: offset_ms trigger needs offset_ms")
            if tt == "on_cue" and trig.get("cue") not in all_cues:
                errors.append(f"{cp}: on_cue references missing cue "
                              f"'{trig.get('cue')}'")
            if tt == "on_condition":
                validate_condition(trig.get("condition", {}), f"{cp}.trigger",
                                   errors)
            p = cue.get("params") or {}
            if t in ("media.play", "media.play_loop"):
                aid = p.get("asset_id")
                if not aid and not p.get("path"):
                    warnings.append(f"{cp}: media cue has no asset_id/path")
                elif aid and resolve.get("asset") and not resolve["asset"](aid):
                    errors.append(f"{cp}: asset '{aid}' not found")
            if t.startswith("lighting."):
                eff = p.get("effect")
                if eff and resolve.get("effect") \
                        and not resolve["effect"](eff):
                    errors.append(f"{cp}: lighting effect '{eff}' not found")
            if t == "control.transition":
                to = p.get("to_scene")
                if to not in scene_ids:
                    errors.append(f"{cp}: transition to missing scene '{to}'")
            if t == "control.branch":
                for leg in ("then", "else"):
                    to = (p.get(leg) or {}).get("to_scene")
                    if to is not None and to not in scene_ids:
                        errors.append(f"{cp}: branch.{leg} to missing scene "
                                      f"'{to}'")
            if t == "control.random":
                for to in p.get("options") or []:
                    if to not in scene_ids:
                        errors.append(f"{cp}: random option to missing "
                                      f"scene '{to}'")
            if t == "control.wait_event" and not p.get("event"):
                errors.append(f"{cp}: wait_event needs params.event")
            cond = cue.get("condition")
            if cond:
                validate_condition(cond, f"{cp}.condition", errors)
            if cue.get("timeout_ms") is not None and \
                    not isinstance(cue["timeout_ms"], (int, float)):
                errors.append(f"{cp}: timeout_ms must be a number")
        for i, tr in enumerate(s.get("transitions", [])):
            tp = f"scene {sid} transition[{i}]"
            if tr.get("to_scene") not in scene_ids:
                errors.append(f"{tp}: missing to_scene")
            if "condition" in tr:
                validate_condition(tr["condition"], tp, errors)
            elif "event" not in tr and tr != s.get("transitions", [])[-1]:
                warnings.append(f"{tp}: non-final transition without "
                                f"condition/event is unreachable guard")
    caps_req = exp.get("capabilities_required") or []
    if resolve.get("capability"):
        for cap in caps_req:
            if not resolve["capability"](cap):
                errors.append(f"required capability '{cap}' unavailable")
    caps_opt = exp.get("capabilities_optional") or []
    if resolve.get("capability"):
        for cap in caps_opt:
            if not resolve["capability"](cap):
                warnings.append(f"optional capability '{cap}' unavailable")
    return {"errors": errors, "warnings": warnings}


def cue_defaults(cue):
    """Fill cue defaults — single normalization point used by both the
    publisher and the Director."""
    c = dict(cue)
    c.setdefault("name", c.get("id") or cue_type(cue))
    c.setdefault("trigger", {"type": "immediate"})
    c.setdefault("params", {})
    c.setdefault("required", False)         # optional by default
    c.setdefault("retry", {"count": 0, "delay_ms": 500})
    c.setdefault("on_failure", "continue")  # continue|skip_scene|abort
    c.setdefault("shared", False)
    c.setdefault("completion", {"type": "ack"})
    return c
