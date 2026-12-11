"""Production report model builder — shared between Studio (render +
JSON API) and tests.

Pure-python and I/O-free: callers inject resolvers for assets, clip
names and categories so the same builder works against the Studio DB,
a package definition, or unit-test fixtures.

Report types: storyboard | script | cuesheet. The experience flow
graph is always built — every report embeds it.

Creative metadata (optional, backward-compatible scene keys —
definitions without them report "not recorded" markers, they never
fail validation):

    scene.synopsis           short logline for the scene
    scene.intent             creative intent / directorial note
    scene.dialogue           script text or transcript for the scene
    scene.character          speaking / featured character
    scene.location           scene setting
    scene.production_notes   freeform production notes
    scene.thumb_ts           storyboard thumbnail timestamp (seconds
                             into the representative clip)

Cue-level script metadata (optional params):
    params.line              spoken line for voice.* / dialogue media cues
    params.alt_lines         list of alternate takes
    params.prompt            guest prompt for interaction.await
    params.expects           expected guest responses (list)
    params.fallback_line     timeout / fallback dialogue
"""

from .experience_contract import cue_type, cue_action_label

REPORT_TYPES = ["storyboard", "script", "cuesheet"]

PAPERS = {"letter": "Letter", "a4": "A4"}
LAYOUTS = {"standard", "annotated", "compact"}

# Scene keys that are creative metadata (not execution semantics).
CREATIVE_SCENE_KEYS = ["synopsis", "intent", "dialogue", "character",
                       "location", "production_notes", "thumb_ts"]

MEDIA_CUE_TYPES = {"media.play", "media.play_loop", "media.play_category"}
DIALOGUE_CUE_TYPES = {"voice.dialogue", "voice.speak", "voice.think"}

_MISSING = "not recorded"


def _norm_defn(defn):
    """Accept either draft shape ({scenes, entry_scene, ...}) or the
    compiled/published wrapper ({experience:{...}, scenes})."""
    d = defn or {}
    exp = d.get("experience") or {}
    return {
        "entry_scene": d.get("entry_scene") or exp.get("entry_scene"),
        "activation": d.get("activation") or exp.get("activation") or {},
        "scenes": d.get("scenes") or [],
        "experience": exp,
    }


def cue_duration(cue, duration_fn=None):
    """Known seconds for a cue, or None when indeterminate."""
    p = cue.get("params") or {}
    if p.get("loop"):
        return None
    comp = (cue.get("completion") or {}).get("type", "ack")
    if comp == "duration_ms":
        try:
            return (cue.get("completion") or {}).get("duration_ms", 0) / 1000.0
        except (TypeError, ValueError):
            return None
    if p.get("sim_duration_ms"):
        return p["sim_duration_ms"] / 1000.0
    if p.get("duration_s"):
        try:
            return float(p["duration_s"])
        except (TypeError, ValueError):
            return None
    if duration_fn:
        return duration_fn(cue)
    return None


def scene_estimate(scene, duration_fn=None):
    """Estimated scene seconds: serial on_cue chains add, parallel
    cues take the max. Returns (seconds|None, indeterminate)."""
    cues = scene.get("cues") or []
    ends = {}
    total, indet, any_d = 0.0, False, False
    for c in cues:
        trig = c.get("trigger") or {"type": "immediate"}
        tt = trig.get("type", "immediate")
        d = cue_duration(c, duration_fn)
        if d is not None:
            any_d = True
        start, s_indet = 0.0, False
        if tt == "offset_ms":
            start = (trig.get("offset_ms") or 0) / 1000.0
        elif tt == "on_cue":
            pe = ends.get(trig.get("cue"))
            if pe is None:
                s_indet = True
            else:
                start = pe
        elif tt != "immediate":
            s_indet = True
        if s_indet:
            indet = True
        end = None if (d is None or s_indet) else start + d
        ends[c.get("id")] = end
        if end is not None:
            total = max(total, end)
    if not any_d:
        return None, indet
    return total, indet


def trigger_label(cue):
    t = cue.get("trigger") or {"type": "immediate"}
    tt = t.get("type", "immediate")
    if tt == "immediate":
        return "on scene entry"
    if tt == "offset_ms":
        return f"after {(t.get('offset_ms') or 0) / 1000.0:.1f}s"
    if tt == "on_cue":
        return f"after cue '{t.get('cue')}'"
    if tt == "on_event":
        return f"on event '{t.get('event')}'"
    if tt == "on_condition":
        return "when condition met"
    if tt == "scene_exit":
        return "on scene exit"
    if tt == "manual":
        return "manual"
    if tt == "timeout":
        return "at scene timeout"
    return tt


def _condition_text(cond):
    """Compact human-readable condition for edges/rows."""
    if not isinstance(cond, dict):
        return ""
    if "all" in cond:
        return "all(" + ", ".join(_condition_text(c)
                                  for c in cond["all"]) + ")"
    if "any" in cond:
        return "any(" + ", ".join(_condition_text(c)
                                  for c in cond["any"]) + ")"
    if "not" in cond:
        return "not " + _condition_text(cond["not"])
    f, op, v = cond.get("field"), cond.get("op", "eq"), cond.get("value")
    if f == "var" and isinstance(v, dict):
        return f"var.{v.get('name')}={v.get('equals')}"
    if f == "cue_completed":
        return f"cue '{v}' completed"
    if f == "random_pct":
        return f"rand {op} {v}%"
    if op == "present":
        return f"{f} present"
    if op == "truthy":
        return f"{f}"
    if op == "falsy":
        return f"not {f}"
    return f"{f} {op} {v!r}"


def _resolve_asset(cue, res):
    """Find the media/audio asset a cue refers to.
    Returns (ref_dict, asset_dict|None) — ref always identifies the
    logical target; asset is the resolved record when available."""
    p = cue.get("params") or {}
    if p.get("asset_id"):
        a = (res.get("asset") or (lambda i: None))(p["asset_id"])
        return {"kind": "asset", "id": p["asset_id"]}, a
    if p.get("clip"):
        a = (res.get("asset_by_name") or (lambda n: None))(p["clip"])
        return {"kind": "clip", "name": p["clip"]}, a
    if p.get("category"):
        cats = (res.get("assets_by_category") or (lambda c, ch: []))(
            p["category"], p.get("character_id"))
        a = cats[0] if cats else None
        return {"kind": "category", "name": p["category"],
                "character_id": p.get("character_id"),
                "choices": len(cats)}, a
    if p.get("group"):
        return {"kind": "group", "name": p["group"]}, None
    if p.get("path"):
        return {"kind": "path", "name": p["path"]}, None
    return None, None


def cue_row(cue, res):
    """Technical cue-sheet row + asset resolution + warnings."""
    p = cue.get("params") or {}
    t = cue_type(cue)
    ref, asset = _resolve_asset(cue, res)
    row = {
        "id": cue.get("id"),
        "name": cue.get("name") or cue.get("id"),
        "type": t,
        "label": cue_action_label(t),
        "trigger": trigger_label(cue),
        "completion": (cue.get("completion") or {}).get("type", "ack"),
        "required": bool(cue.get("required")),
        "on_failure": cue.get("on_failure", "continue"),
        "timeout_ms": cue.get("timeout_ms"),
        "duration_s": cue_duration(cue, res.get("duration")),
        "shared": bool(cue.get("shared")),
        "ref": ref,
        "asset": asset,
        "missing": ref is not None and asset is None
        and ref["kind"] in ("asset", "clip", "category"),
        "condition": _condition_text(cue.get("condition"))
        if cue.get("condition") else "",
        "detail": _cue_detail(t, p, asset),
        "line": p.get("line") or p.get("text"),
        "alt_lines": p.get("alt_lines") or [],
        "prompt": p.get("prompt"),
        "expects": p.get("expects") or p.get("responses") or [],
        "fallback_line": p.get("fallback_line") or p.get("fallback"),
    }
    return row


def _cue_detail(t, p, asset):
    """One-line technical detail for the cue-sheet / storyboard."""
    bits = []
    if t in MEDIA_CUE_TYPES or t.startswith("audio."):
        if asset:
            bits.append(asset.get("name") or "?")
            if asset.get("version"):
                bits.append(f"v{asset['version']}")
            if asset.get("duration_sec"):
                bits.append(f"{asset['duration_sec']:.1f}s")
        for k in ("clip", "category", "group", "path"):
            if not asset and p.get(k):
                bits.append(f"{k}:{p[k]}")
        if p.get("bus"):
            bits.append(f"bus {p['bus']}")
        if p.get("gain") is not None:
            bits.append(f"gain {p['gain']}%")
        if p.get("loop"):
            bits.append("loop")
        if p.get("dialogue"):
            bits.append("dialogue")
    if t.startswith("lighting."):
        for k in ("effect", "scene", "zone", "color", "brightness"):
            if p.get(k) is not None:
                bits.append(f"{k} {p[k]}")
    if t.startswith("physical."):
        if p.get("effect"):
            bits.append(f"effect {p['effect']}")
    if t == "control.wait_event":
        bits.append(f"event {p.get('event')}")
    if t == "control.wait_cues":
        bits.append("cues " + ", ".join(p.get("cues") or []))
    if t == "control.transition":
        bits.append(f"→ {p.get('to_scene')}")
    if t == "control.branch":
        bits.append("if " + _condition_text(p.get("condition") or {}))
    if t == "control.random":
        bits.append("options " + ", ".join(p.get("options") or []))
    if p.get("fade_in_ms"):
        bits.append(f"fade {p['fade_in_ms']}ms")
    return " · ".join(str(b) for b in bits if b != "")


def _thumb(scene, cues, res):
    """Representative visual for the storyboard panel: first media cue
    with a resolvable video/image asset. thumb_ts (seconds) overrides
    the default frame offset (~30% in)."""
    ts = scene.get("thumb_ts")
    for row in cues:
        if row["type"] not in MEDIA_CUE_TYPES or not row.get("asset"):
            continue
        a = row["asset"]
        kind = "image" if (a.get("asset_type") or "") in (
            "image", "animation") else "video"
        if ts is None:
            dur = a.get("duration_sec")
            ts = round(dur * 0.3, 2) if dur else 1.0
        return {"asset_id": a.get("asset_id") or a.get("id"),
                "name": a.get("name"), "kind": kind, "ts": ts,
                "custom": scene.get("thumb_ts") is not None,
                "url": a.get("preview_url"),
                "ref": row["ref"]}
    # no resolvable local asset — report the logical ref if any
    for row in cues:
        if row["type"] in MEDIA_CUE_TYPES and row.get("ref"):
            return {"kind": "missing", "name": None, "ref": row["ref"],
                    "ts": ts}
    return None


def _script_lines(scene, rows, res):
    """Ordered script blocks: dialogue / direction / listen / branch."""
    blocks = []
    dlg = scene.get("dialogue")
    emitted = False
    for r in rows:
        t = r["type"]
        if t in DIALOGUE_CUE_TYPES or t in MEDIA_CUE_TYPES:
            text = r.get("line")
            speaks = t in DIALOGUE_CUE_TYPES or r.get("params_dialogue")
            if text or speaks:
                blocks.append({"kind": "dialogue", "cue": r["id"],
                               "character": scene.get("character"),
                               "text": text,
                               "ref": r.get("ref"),
                               "missing": text is None})
                emitted = True
            for alt in r.get("alt_lines") or []:
                blocks.append({"kind": "alt", "cue": r["id"], "text": alt})
        if t == "interaction.await":
            blocks.append({
                "kind": "listen", "cue": r["id"],
                "prompt": r.get("prompt"),
                "expects": r.get("expects") or [],
                "fallback": r.get("fallback_line")})
        if t == "control.branch":
            p = r.get("_params") or {}
            blocks.append({"kind": "branch", "cue": r["id"],
                           "condition": _condition_text(
                               p.get("condition") or {}),
                           "then": (p.get("then") or {}).get("to_scene"),
                           "else": (p.get("else") or {}).get("to_scene")})
        if t == "control.random":
            blocks.append({"kind": "branch", "cue": r["id"],
                           "condition": "random choice",
                           "options": (r.get("_params") or {})
                           .get("options") or []})
    if dlg:
        block = {"kind": "dialogue", "cue": None,
                 "character": scene.get("character"), "text": dlg,
                 "ref": None, "missing": False}
        if not emitted:
            blocks.insert(0, block)
        else:
            block["note"] = "scene transcript"
            blocks.append(block)
    return blocks


def _media_clip_rows(scene, rows, res):
    """Media cue warnings: missing assets / not-deployed."""
    out = []
    for r in rows:
        if r["type"] in MEDIA_CUE_TYPES or r["type"].startswith("audio."):
            if r.get("missing"):
                ref = r.get("ref") or {}
                out.append(
                    f"scene {scene.get('id')} cue '{r['id']}': "
                    f"{ref.get('kind')} '{ref.get('id') or ref.get('name')}' "
                    "not found in the library")
    return out


def _transition_label(tr):
    if tr.get("event"):
        return f"on '{tr['event']}'"
    if tr.get("condition"):
        return "if " + _condition_text(tr["condition"])
    return "otherwise"


def _timeout_target(scene, scenes_by_id):
    """Resolve timeout_behavior → (target_scene_id|terminal, label)."""
    tb = scene.get("timeout_behavior") or "abort"
    if tb == "abort":
        return "__aborted__", "abort on timeout"
    if tb == "departure":
        dep = next((s.get("id") for s in scenes_by_id.values()
                    if s.get("stage") == "departure"), None)
        return (dep or "__aborted__"), \
            "timeout → departure" if dep else "timeout → abort (no departure scene)"
    if tb == "next":
        if scene.get("next"):
            return scene["next"], "timeout → next"
        return "__completed__", "timeout → complete"
    if isinstance(tb, str) and tb.startswith("scene:"):
        return tb.split(":", 1)[1], "timeout"
    return "__aborted__", f"timeout ({tb})"


def scene_model(scene, idx, scenes_by_id, res):
    rows = []
    for c in scene.get("cues") or []:
        r = cue_row(c, res)
        r["_params"] = c.get("params") or {}
        r["params_dialogue"] = bool((c.get("params") or {}).get("dialogue"))
        rows.append(r)
    est, indet = scene_estimate(scene, res.get("duration"))
    ttarget, tlabel = _timeout_target(scene, scenes_by_id)
    transitions = [{"label": _transition_label(t),
                    "event": t.get("event"),
                    "condition": _condition_text(t["condition"])
                    if t.get("condition") else "",
                    "to_scene": t.get("to_scene")}
                   for t in scene.get("transitions") or []]
    media = [r for r in rows if r["type"] in MEDIA_CUE_TYPES]
    lighting = [r for r in rows if r["type"].startswith("lighting.")]
    audio = [r for r in rows if r["type"].startswith("audio.")]
    interaction = [r for r in rows if r["type"].startswith("interaction.")]
    m = {
        "num": idx + 1,
        "id": scene.get("id"),
        "name": scene.get("name") or scene.get("id"),
        "stage": scene.get("stage") or "engagement",
        "completion": scene.get("completion") or "all_cues_done",
        "next": scene.get("next"),
        "timeout_s": scene.get("timeout_s"),
        "timeout_target": ttarget,
        "timeout_label": tlabel,
        "synopsis": scene.get("synopsis"),
        "intent": scene.get("intent"),
        "dialogue_meta": scene.get("dialogue"),
        "character": scene.get("character"),
        "location": scene.get("location"),
        "production_notes": scene.get("production_notes"),
        "description": scene.get("description"),
        "thumb_ts": scene.get("thumb_ts"),
        "thumb": _thumb(scene, rows, res),
        "cues": rows,
        "media": media,
        "lighting": lighting,
        "audio": audio,
        "interaction": interaction,
        "transitions": transitions,
        "est_duration_s": est,
        "duration_indeterminate": indet,
        "script": _script_lines(scene, rows, res),
    }
    return m


# --------------------------------------------------------------------- flow

_NODE_W, _NODE_H = 150, 46
_COL_GAP, _ROW_GAP = 90, 26


def flow_graph(scenes, entry_scene):
    """Layered flow graph, loop-safe.

    Nodes: one per scene + synthetic terminal nodes (__start__,
    __completed__, __aborted__). Edges: next, event/condition
    transitions, timeout destinations, control.transition/branch/
    random cues, control.complete, and sink-scene completion.
    Layout: BFS depth = column; nodes per column stack vertically.
    """
    scenes = scenes or []
    by_id = {s.get("id"): s for s in scenes}
    nodes = [{"id": "__start__", "label": "START", "kind": "entry",
              "stage": "", "num": 0}]
    for i, s in enumerate(scenes):
        nodes.append({"id": s.get("id"), "label": s.get("name") or
                      s.get("id"), "kind": "scene",
                      "stage": s.get("stage") or "", "num": i + 1})
    nodes += [{"id": "__completed__", "label": "COMPLETED → dormant",
               "kind": "terminal", "stage": "", "num": 0},
              {"id": "__aborted__", "label": "ABORTED", "kind": "terminal",
               "stage": "", "num": 0}]

    edges = []
    entry = entry_scene or (scenes[0].get("id") if scenes else None)
    if entry in by_id:
        edges.append({"from": "__start__", "to": entry, "kind": "entry",
                      "label": "entry"})

    out_degree = {s.get("id"): 0 for s in scenes}
    for s in scenes:
        sid = s.get("id")
        if s.get("next"):
            edges.append({"from": sid, "to": s["next"], "kind": "next",
                          "label": "next"})
            out_degree[sid] += 1
        for tr in s.get("transitions") or []:
            edges.append({"from": sid, "to": tr.get("to_scene"),
                          "kind": "event" if tr.get("event") else
                          ("condition" if tr.get("condition") else "else"),
                          "label": _transition_label(tr)})
            out_degree[sid] += 1
        for c in s.get("cues") or []:
            t, p = cue_type(c), c.get("params") or {}
            if t == "control.transition":
                edges.append({"from": sid, "to": p.get("to_scene"),
                              "kind": "cue", "label": c.get("id")})
                out_degree[sid] += 1
            elif t == "control.branch":
                for leg in ("then", "else"):
                    to = (p.get(leg) or {}).get("to_scene")
                    edges.append({"from": sid, "to": to, "kind": "branch",
                                  "label": f"{c.get('id')}:{leg}"})
                    out_degree[sid] += 1
            elif t == "control.random":
                for opt in p.get("options") or []:
                    edges.append({"from": sid, "to": opt, "kind": "random",
                                  "label": f"{c.get('id')}: random"})
                    out_degree[sid] += 1
            elif t == "control.complete":
                edges.append({"from": sid, "to": "__completed__",
                              "kind": "complete",
                              "label": c.get("id")})
                out_degree[sid] += 1
        if s.get("timeout_s"):
            tt, tl = _timeout_target(s, by_id)
            edges.append({"from": sid, "to": tt, "kind": "timeout",
                          "label": tl})
            # timeout is a failure path — doesn't count as a happy-path exit

    # sink scenes (except the dormant wait) drain to completed
    for s in scenes:
        sid = s.get("id")
        if out_degree.get(sid, 0) == 0 and (s.get("completion") or
                                            "all_cues_done") != "manual":
            edges.append({"from": sid, "to": "__completed__",
                          "kind": "end", "label": "ends"})

    edges = [e for e in edges if e["to"]]

    # BFS layering — cycles stop at already-assigned depths
    depth = {"__start__": 0}
    queue = [entry] if entry in by_id else []
    if entry in by_id:
        depth[entry] = 1
    while queue:
        cur = queue.pop(0)
        for e in edges:
            if e["from"] != cur:
                continue
            to = e["to"]
            d = depth[cur] + 1
            if to == "__start__":
                continue
            if to not in depth or d < depth[to]:
                depth[to] = d
                queue.append(to)
    # unreachable scenes get their own columns after the reachable span
    maxd = max(depth.values()) if depth else 0
    for s in scenes:
        sid = s.get("id")
        if sid not in depth:
            maxd += 1
            depth[sid] = maxd
    last = (max(depth.values()) if depth else 0) + 1
    for t in ("__completed__", "__aborted__"):
        depth[t] = last

    cols = {}
    for nid, d in depth.items():
        cols.setdefault(d, []).append(nid)
    coords = {}
    for d in sorted(cols):
        for row, nid in enumerate(sorted(cols[d])):
            coords[nid] = {"x": 20 + d * (_NODE_W + _COL_GAP),
                           "y": 20 + row * (_NODE_H + _ROW_GAP)}
    for n in nodes:
        c = coords.get(n["id"], {"x": 20, "y": 20})
        n.update({"x": c["x"], "y": c["y"],
                  "w": _NODE_W, "h": _NODE_H})
    w = 40 + (max(depth.values()) + 1) * (_NODE_W + _COL_GAP)
    h = 40 + max(len(v) for v in cols.values()) * (_NODE_H + _ROW_GAP)
    nmap = {n["id"]: n for n in nodes}
    for e in edges:
        a, b = nmap.get(e["from"]), nmap.get(e["to"])
        if not a or not b:
            continue
        e["x1"], e["y1"] = a["x"] + a["w"], a["y"] + a["h"] / 2
        e["x2"], e["y2"] = b["x"], b["y"] + b["h"] / 2
        if b["x"] <= a["x"]:            # loop-back edge — leave via top
            e["x1"], e["y1"] = a["x"] + a["w"] / 2, a["y"]
            e["x2"], e["y2"] = b["x"] + b["w"] / 2, b["y"] + b["h"]
        e["lx"], e["ly"] = (e["x1"] + e["x2"]) / 2, (e["y1"] + e["y2"]) / 2
    return {"nodes": nodes, "edges": edges,
            "width": int(w), "height": int(h)}


# -------------------------------------------------------------------- build

def build_report(defn, meta, res=None):
    """Compose the report model.

    defn: draft or compiled definition dict.
    meta: {id, name, version, status, which, generated_at, character}
    res:  {"asset": fn(aid)->dict|None,
           "asset_by_name": fn(name)->dict|None,
           "assets_by_category": fn(cat, char)->[dict],
           "duration": fn(cue)->s|None}
    """
    res = res or {}
    nd = _norm_defn(defn)
    scenes = nd["scenes"]
    by_id = {s.get("id"): s for s in scenes}
    models = [scene_model(s, i, by_id, res) for i, s in enumerate(scenes)]
    warnings = []
    for s, m in zip(scenes, models):
        warnings.extend(_media_clip_rows(s, m["cues"], res))
        speaks = any(b["kind"] == "dialogue" for b in m["script"])
        if speaks and not any(b.get("text") for b in m["script"]
                              if b["kind"] == "dialogue") \
                and not m["dialogue_meta"]:
            m["script_missing"] = True
    flow = flow_graph(scenes, nd["entry_scene"])
    return {
        "meta": meta,
        "activation": nd["activation"],
        "scenes": models,
        "flow": flow,
        "warnings": warnings,
        "counts": {
            "scenes": len(models),
            "cues": sum(len(m["cues"]) for m in models),
            "missing_assets": sum(
                1 for m in models for r in m["cues"] if r["missing"]),
        },
    }
