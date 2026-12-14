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
SUBSYSTEMS = ["media", "lighting", "audio", "voice", "physical",
              "interaction", "control"]

CUE_TYPES = {
    "media": ["black", "play", "play_loop", "play_category",
              "stop", "animation_state"],
    "lighting": ["effect", "zone", "transition", "set", "fade", "off"],
    "audio": ["play", "loop", "fade", "stop", "pause", "resume",
              "volume", "set_volume", "set_mute", "play_group",
              "apply_preset", "stop_all"],
    "voice": ["dialogue", "listen", "think", "speak"],
    "interaction": ["arm", "await", "cancel", "calibrate"],
    "physical": ["effect", "stop", "reset"],
    "control": ["wait_event", "wait_cues", "branch", "random",
                "transition", "complete"],
}
ALL_CUE_TYPES = {f"{s}.{t}" for s, ts in CUE_TYPES.items() for t in ts}

# ------------------------------------------------------------- action meta
# Human-facing labels for the Studio cue-action picker — derived from
# CUE_TYPES so the picker can never offer an unsupported action.
CUE_ACTION_META = {
    "media.play":           {"label": "Play specific video or image",
                             "group": "Media"},
    "media.play_loop":      {"label": "Play video or image (looping)",
                             "group": "Media"},
    "media.play_category":  {"label": "Play video by category",
                             "group": "Media"},
    "media.black":          {"label": "Show black frame",
                             "group": "Media"},
    "media.stop":           {"label": "Stop media playback",
                             "group": "Media"},
    "media.animation_state": {"label": "Set animation state",
                              "group": "Media"},
    "lighting.effect":      {"label": "Start lighting effect",
                             "group": "Lighting"},
    "lighting.zone":        {"label": "Set lighting zone scene",
                             "group": "Lighting"},
    "lighting.transition":  {"label": "Transition lighting",
                             "group": "Lighting"},
    "lighting.set":         {"label": "Set lighting brightness",
                             "group": "Lighting"},
    "lighting.fade":        {"label": "Fade lighting",
                             "group": "Lighting"},
    "lighting.off":         {"label": "Lights off",
                             "group": "Lighting"},
    "audio.play":           {"label": "Play audio asset",
                             "group": "Audio"},
    "audio.loop":           {"label": "Play audio asset (looping)",
                             "group": "Audio"},
    "audio.play_group":     {"label": "Play sound group",
                             "group": "Audio"},
    "audio.apply_preset":   {"label": "Apply audio preset",
                             "group": "Audio"},
    "audio.set_volume":     {"label": "Set bus volume",
                             "group": "Audio"},
    "audio.volume":         {"label": "Set bus volume",
                             "group": "Audio"},
    "audio.set_mute":       {"label": "Mute / unmute bus",
                             "group": "Audio"},
    "audio.fade":           {"label": "Fade audio",
                             "group": "Audio"},
    "audio.stop":           {"label": "Stop audio",
                             "group": "Audio"},
    "audio.stop_all":       {"label": "Stop all audio",
                             "group": "Audio"},
    "audio.pause":          {"label": "Pause audio",
                             "group": "Audio"},
    "audio.resume":         {"label": "Resume audio",
                             "group": "Audio"},
    "voice.dialogue":       {"label": "Character dialogue",
                             "group": "Voice"},
    "voice.listen":         {"label": "Listen for speech",
                             "group": "Voice"},
    "voice.think":          {"label": "Thinking state",
                             "group": "Voice"},
    "voice.speak":          {"label": "Speak response",
                             "group": "Voice"},
    "interaction.arm":      {"label": "Arm guest interaction",
                             "group": "Guest interaction"},
    "interaction.await":    {"label": "Wait for guest response",
                             "group": "Guest interaction"},
    "interaction.cancel":   {"label": "Cancel guest interaction",
                             "group": "Guest interaction"},
    "interaction.calibrate": {"label": "Calibrate ambient microphone",
                              "group": "Guest interaction"},
    "physical.effect":      {"label": "Physical effect",
                             "group": "Physical"},
    "physical.stop":        {"label": "Stop physical effect",
                             "group": "Physical"},
    "physical.reset":       {"label": "Reset physical effects",
                             "group": "Physical"},
    "control.wait_event":   {"label": "Wait for event",
                             "group": "Experience control"},
    "control.wait_cues":    {"label": "Wait for cues to finish",
                             "group": "Experience control"},
    "control.transition":   {"label": "Go to scene",
                             "group": "Experience control"},
    "control.branch":       {"label": "Conditional scene branch",
                             "group": "Experience control"},
    "control.random":       {"label": "Random scene choice",
                             "group": "Experience control"},
    "control.complete":     {"label": "End experience",
                             "group": "Experience control"},
}


def cue_action_label(ctype):
    return (CUE_ACTION_META.get(ctype) or {}).get("label") or ctype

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

# Human-facing trigger/completion labels for the visual cue editor.
TRIGGER_META = {
    "immediate":   {"label": "When the scene begins"},
    "offset_ms":   {"label": "After a delay"},
    "on_cue":      {"label": "After another cue completes"},
    "on_event":    {"label": "When an event occurs"},
    "on_condition": {"label": "When a condition is met"},
    "scene_exit":  {"label": "As the scene exits"},
    "manual":      {"label": "Manually (operator only)"},
    "timeout":     {"label": "At scene timeout"},
}
COMPLETION_META = {
    "ack":         {"label": "Continue once the action is accepted"},
    "adapter":     {"label": "Wait until it actually finishes"},
    "duration_ms": {"label": "Wait a fixed time"},
    "event":       {"label": "Wait for an event"},
}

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
    # guest interaction (v0.7 — Guest Interaction Engine;
    # classified/unrecognized — response classification, contract 1.1)
    "interaction.armed", "interaction.listening",
    "interaction.speech_started", "interaction.speech_ended",
    "interaction.response_complete", "interaction.classified",
    "interaction.unrecognized", "interaction.timeout",
    "interaction.cancelled", "interaction.error",
    # ambient calibration (v0.12 — experience-driven quiet-room
    # measurement; scene transitions subscribe to the terminal three)
    "interaction.calibration_started",
    "interaction.calibration_progress",
    "interaction.calibration_retry",
    "interaction.calibration_retry_wait_over",
    "interaction.calibration_completed",
    "interaction.calibration_failed",
    "interaction.calibration_cancelled",
    # speech recognition (v0.8 — Voice Activation;
    # interaction.* — session-scoped response classification)
    "speech.started", "speech.ended",
    "speech.recognition.partial", "speech.recognition.final",
    "speech.activation.matched", "speech.activation.rejected",
    "speech.recognition.error", "speech.mode_changed",
    "speech.inhibited", "speech.resumed",
    "speech.interaction.session_started",
    "speech.interaction.session_ended",
    "speech.interaction.matched", "speech.interaction.unmatched",
    # experience sequencing (v0.12 — group selections resolve at
    # activation; sequence bookkeeping is report-visible)
    "speech.sequence_updated", "speech.sequence_reset",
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
    "interaction.arm": "microphone", "interaction.await": "microphone",
    "interaction.cancel": "microphone",
    "interaction.calibrate": "microphone",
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
    # guest interaction (contributed by the interaction subsystem's
    # cond_ctx): engine state + last session outcome
    "interaction_state",   # idle|armed|listening|speech_active|...
    "interaction_result",  # response_complete|timeout|cancelled|error
    # response classification (contract 1.1) — set when the session's
    # responses spec classified a transcript
    "interaction_category",     # category name from responses.categories
    "interaction_text",         # transcript that classified
    "interaction_confidence",   # recognizer confidence 0..1
    # ambient calibration (contributed by the interaction subsystem's
    # cond_ctx) — post-attempt outcome drives success/fallback branches
    "interaction_calibrating",  # bool — measurement in flight
    "calibration_outcome",      # completed|failed|cancelled|None
    "calibration_ambient_dbfs", # measured floor on success
    "calibration_reason",       # rejection/cancel reason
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


# ---------------------------------------------------------------- responses
# Response-classification spec on interaction.arm/await cue params:
# {"responses": {"categories": {name: [phrases]}, "match": ...,
#               "fuzzy_threshold": ..., "confidence_min": ...,
#               "timeout_s": ...}}. Validated at authoring/import time;
# the runtime normalizes the same shape on arm.
def validate_responses_spec(spec):
    """Validate + normalize a response-classification spec.
    Returns (clean_spec, [errors]) — clean is None when unusable."""
    from shared import constants as C
    errors = []
    if not isinstance(spec, dict):
        return None, ["responses must be an object"]
    clean = dict(C.INTERACTION_RESPONSE_DEFAULTS)
    cats = spec.get("categories")
    if not isinstance(cats, dict) or not cats:
        errors.append("responses.categories must be a non-empty "
                      "object of category -> [phrases]")
        cats = {}
    clean_cats = {}
    for name, phrases in cats.items():
        cname = str(name or "").strip()
        if not cname:
            errors.append("responses.categories: empty category name")
            continue
        plist = [str(p).strip() for p in (phrases or [])
                 if str(p or "").strip()] \
            if isinstance(phrases, (list, tuple)) else []
        if not plist:
            errors.append(f"responses category '{cname}' needs a "
                          f"non-empty phrase list")
            continue
        clean_cats[cname] = plist
    clean["categories"] = clean_cats
    if cats and not clean_cats:
        errors.append("responses.categories has no usable category")
    m = spec.get("match", clean["match"])
    if m not in C.INTERACTION_RESPONSE_MATCHES:
        errors.append(f"responses.match must be one of "
                      f"{C.INTERACTION_RESPONSE_MATCHES}, got {m!r}")
        m = clean["match"]
    clean["match"] = m
    try:
        ft = float(spec.get("fuzzy_threshold",
                            clean["fuzzy_threshold"]))
        if not (0.3 <= ft <= 1.0):
            raise ValueError
        clean["fuzzy_threshold"] = ft
    except (TypeError, ValueError):
        errors.append("responses.fuzzy_threshold must be 0.3..1.0")
    cm = spec.get("confidence_min")
    if cm is not None:
        try:
            cm = float(cm)
            if not (0.0 <= cm <= 1.0):
                raise ValueError
            clean["confidence_min"] = cm
        except (TypeError, ValueError):
            errors.append("responses.confidence_min must be 0.0..1.0 "
                          "or null")
    ts = spec.get("timeout_s")
    if ts is not None:
        try:
            ts = float(ts)
            if not (1 <= ts <= 120):
                raise ValueError
            clean["timeout_s"] = ts
        except (TypeError, ValueError):
            errors.append("responses.timeout_s must be 1..120 or null")
    if errors:
        return None, errors
    return clean, []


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
            if t in ("interaction.arm", "interaction.await") and \
                    p.get("responses") is not None:
                _rs, _rerrs = validate_responses_spec(p["responses"])
                for e in _rerrs:
                    errors.append(f"{cp}: {e}")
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

    # -- choreography checks (Sprint 6.1): cycles, surface conflicts,
    # required-cue completion, scene timeout vs known durations -------
    for s in scenes:
        sid = s.get("id")
        cues = s.get("cues") or []
        by_id = {c.get("id"): c for c in cues}

        # circular on_cue dependencies (DFS over the dependency edges)
        deps = {c.get("id"): (c.get("trigger") or {}).get("cue")
                for c in cues
                if (c.get("trigger") or {}).get("type") == "on_cue"}
        WHITE, GREY, BLACK = 0, 1, 2
        color = {}
        def _visit(n):
            color[n] = GREY
            m = deps.get(n)
            if m in deps:
                if color.get(m) == GREY:
                    return True
                if color.get(m, WHITE) == WHITE and _visit(m):
                    return True
            color[n] = BLACK
            return False
        for n in deps:
            if color.get(n, WHITE) == WHITE and _visit(n):
                errors.append(f"scene {sid}: circular cue dependency "
                              f"involving '{n}'")
                break

        # display-surface conflicts: cues that each exclusively own the
        # display cannot be scheduled to overlap (director serializes,
        # which would stall or starve a required cue).
        disp = [c for c in cues if cue_resource(c) == "display"]
        if len(disp) > 1:
            def _tr_sig(c):
                t = c.get("trigger") or {"type": "immediate"}
                return (t.get("type", "immediate"), t.get("cue"),
                        t.get("event"), t.get("offset_ms"))
            sigs = {}
            for c in disp:
                sigs.setdefault(_tr_sig(c), []).append(c.get("id"))
            for ids in sigs.values():
                if len(ids) > 1:
                    warnings.append(
                        f"scene {sid}: cues {ids} request the playback "
                        f"surface simultaneously — the runtime "
                        f"serializes them; order with 'after another "
                        f"cue completes' if a sequence is intended")
            unordered = [c.get("id") for c in disp
                         if deps.get(c.get("id")) is None
                         and (c.get("trigger") or {}).get(
                             "type", "immediate") in
                         ("immediate", "offset_ms", "on_event",
                          "on_condition")]
            if len(unordered) > 1:
                warnings.append(
                    f"scene {sid}: multiple cues use the playback "
                    f"surface without explicit ordering — they will "
                    f"queue in dispatch order, not play together")

        # required media cues that don't wait for real completion
        for c in cues:
            t = cue_type(c)
            comp = (c.get("completion") or {}).get("type", "ack")
            if c.get("required") and t in (
                    "media.play", "media.play_loop",
                    "media.play_category") and comp == "ack":
                warnings.append(
                    f"scene {sid} cue '{c.get('id')}': required "
                    f"playback completes on acknowledgment, not when "
                    f"the clip actually finishes")

        # scene timeout vs known required durations
        if s.get("timeout_s") and resolve.get("duration"):
            est = 0.0
            for c in cues:
                if not c.get("required"):
                    continue
                d = resolve["duration"](c) or 0.0
                if (c.get("trigger") or {}).get("type") == "on_cue":
                    est += d                     # serial: adds up
                else:
                    est = max(est, d)            # parallel: longest
            if est and s["timeout_s"] < est:
                warnings.append(
                    f"scene {sid}: timeout {s['timeout_s']}s may cut "
                    f"off required playback (~{est:.0f}s)")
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
